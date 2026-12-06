"""
Голосовой канал чата: микрофон → кадры по 20 мс → IMA ADPCM (64 кбит/с) → узлу p2p;
входящие кадры от каждого участника → маленький буфер → смешивание → динамики.

Без своих кодеков и библиотек: звук берёт QtMultimedia (входит в PySide6), сжатие —
audioop из стандартной библиотеки Python. Пока человек молчит, пакеты не отправляются.
Эха не гасим — в голосе лучше сидеть в наушниках.
"""
import collections
import struct
import time

try:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop
except ImportError:          # Python 3.13+: модуль убрали
    audioop = None

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QAudioSource, QMediaDevices

RATE = 16000
FRAME = 320 * 2              # 20 мс, 16 бит, моно
CODEC_ADPCM = 1
PLAY_AHEAD = FRAME * 4       # держим в динамиках ~80 мс
MAX_QUEUE = 8                # не больше 160 мс отставания от говорящего
TARGET_RMS = 2600.0          # к этой громкости подтягивается голос каждого


def _fade(frame, up):
    """Плавное нарастание или затухание кадра (убирает щелчки на краях фразы)."""
    import array
    a = array.array("h", frame)
    n = len(a)
    for i in range(n):
        k = i / n if up else 1 - i / n
        a[i] = int(a[i] * k)
    return a.tobytes()


def available():
    return audioop is not None


def _fmt(rate=RATE, ch=1):
    f = QAudioFormat()
    f.setSampleRate(rate)
    f.setChannelCount(ch)
    f.setSampleFormat(QAudioFormat.Int16)
    return f


def _pick_format(dev):
    for rate, ch in ((RATE, 1), (48000, 1), (48000, 2), (44100, 2)):
        f = _fmt(rate, ch)
        if dev.isFormatSupported(f):
            return f
    return _fmt()


class _Peer:
    __slots__ = ("q", "started", "last_seq", "speaking_until", "gain")

    def __init__(self):
        self.q = collections.deque()
        self.started = False
        self.last_seq = None
        self.speaking_until = 0.0
        self.gain = 1.0


class VoiceEngine(QObject):
    levelChanged = Signal(int)        # 0..100 — уровень своего микрофона
    speakingChanged = Signal()        # кто-то начал или перестал говорить
    error = Signal(str)

    def __init__(self, node, parent=None):
        super().__init__(parent)
        self.node = node
        self.active = False
        self.muted = False
        self.deafened = False
        self.peers = {}               # peer_id -> _Peer
        self.src = self.sink = None
        self.src_io = self.sink_io = None
        self.in_fmt = self.out_fmt = None
        self._buf = bytearray()
        self._seq = 0
        self._enc_state = None
        self._rc_in = self._rc_out = None
        self._noise = 300.0
        self._hang = 0
        self._agc = 1.0
        self._was_talking = False
        self._limit = 1.0
        self.me_speaking = False
        self._speak_shown = set()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self._pump)

    # ------------------------------------------------ вкл/выкл
    def start(self, in_dev=None, out_dev=None):
        if self.active:
            return True
        if audioop is None:
            self.error.emit("Голос недоступен в этой сборке (нет audioop).")
            return False
        try:
            ind = in_dev or QMediaDevices.defaultAudioInput()
            outd = out_dev or QMediaDevices.defaultAudioOutput()
            self.in_fmt, self.out_fmt = _pick_format(ind), _pick_format(outd)
            self.src = QAudioSource(ind, self.in_fmt, self)
            self.src.setBufferSize(FRAME * 6 * self._ratio(self.in_fmt))
            self.src_io = self.src.start()
            self.src_io.readyRead.connect(self._on_mic)
            self.sink = QAudioSink(outd, self.out_fmt, self)
            self.sink.setBufferSize(FRAME * 12 * self._ratio(self.out_fmt))
            self.sink_io = self.sink.start()
        except Exception as e:
            self.stop()
            self.error.emit(f"Не удалось открыть звук: {e}")
            return False
        self._buf.clear()
        self._enc_state = None
        self._rc_in = self._rc_out = None
        self.active = True
        self.timer.start()
        return True

    def stop(self):
        self.active = False
        self.timer.stop()
        for dev in (self.src, self.sink):
            if dev is not None:
                try:
                    dev.stop()
                except Exception:
                    pass
                dev.deleteLater()
        self.src = self.sink = self.src_io = self.sink_io = None
        self.peers.clear()
        self.me_speaking = False
        self.speakingChanged.emit()

    @staticmethod
    def _ratio(fmt):
        return max(1, round(fmt.sampleRate() * fmt.channelCount() / RATE))

    def set_muted(self, on):
        self.muted = bool(on)
        self.node.set_muted(self.muted or self.deafened)

    def set_deafened(self, on):
        self.deafened = bool(on)
        self.node.set_muted(self.muted or self.deafened)

    def set_gain(self, peer_id, gain):
        self.peers.setdefault(peer_id, _Peer()).gain = max(0.0, min(3.0, gain))

    def speaking(self):
        now = time.time()
        out = {pid for pid, p in self.peers.items() if p.speaking_until > now}
        return out

    # ------------------------------------------------ микрофон
    def _to_16k_mono(self, data):
        f = self.in_fmt
        if f.channelCount() == 2:
            data = audioop.tomono(data, 2, 0.5, 0.5)
        if f.sampleRate() != RATE:
            data, self._rc_in = audioop.ratecv(data, 2, 1, f.sampleRate(), RATE, self._rc_in)
        return data

    def _on_mic(self):
        if self.src_io is None:
            return
        data = bytes(self.src_io.readAll())
        if not data:
            return
        self._buf += self._to_16k_mono(data)
        while len(self._buf) >= FRAME:
            frame = bytes(self._buf[:FRAME])
            del self._buf[:FRAME]
            self._on_frame(frame)

    def _on_frame(self, frame):
        rms = audioop.rms(frame, 2)
        # порог речи плавает по уровню шума
        if rms < self._noise * 2:
            self._noise = self._noise * 0.995 + rms * 0.005
        self._noise = max(120.0, min(self._noise, 2500.0))
        loud = rms > max(350.0, self._noise * 2.5)
        self._hang = 15 if loud else max(0, self._hang - 1)
        talking = self._hang > 0 and not self.muted and not self.deafened
        self.levelChanged.emit(min(100, int(rms / 60)))
        if talking != self.me_speaking:
            self.me_speaking = talking
            self.speakingChanged.emit()
        if not talking:
            self._enc_state = None
            return
        # выравнивание громкости: тихий микрофон подтягиваем, громкий приглушаем (медленно)
        if loud:
            want = max(0.5, min(4.0, TARGET_RMS / max(rms, 1)))
            self._agc += (want - self._agc) * 0.05
        if self._agc != 1.0:
            frame = audioop.mul(frame, 2, self._agc)
        if self._hang == 15 and not self._was_talking:     # мягкое начало — без щелчка
            frame = _fade(frame, True)
        elif self._hang == 1:                                # мягкий конец
            frame = _fade(frame, False)
        self._was_talking = self._hang > 1
        st = self._enc_state or (0, 0)
        adp, self._enc_state = audioop.lin2adpcm(frame, 2, self._enc_state)
        payload = bytes([CODEC_ADPCM]) + struct.pack(">hB", st[0], st[1]) + adp
        self._seq = (self._seq + 1) & 0xFFFF
        self.node.send_audio(self._seq, payload)

    # ------------------------------------------------ входящий звук (сетевой поток)
    def on_audio(self, peer_id, seq, payload):
        if not self.active or len(payload) < 5 or payload[0] != CODEC_ADPCM:
            return
        valprev, index = struct.unpack(">hB", payload[1:4])
        try:
            pcm, _ = audioop.adpcm2lin(payload[4:], 2, (valprev, min(index, 88)))
        except audioop.error:
            return
        p = self.peers.get(peer_id)
        if p is None:
            p = self.peers[peer_id] = _Peer()
        if p.last_seq is not None:
            d = (seq - p.last_seq) & 0xFFFF
            if d == 0 or d > 0x8000:      # повтор или опоздавший пакет
                return
        p.last_seq = seq
        if audioop.rms(pcm, 2) > 300:
            p.speaking_until = time.time() + 0.35
        p.q.append(pcm)
        while len(p.q) > MAX_QUEUE:
            p.q.popleft()

    # ------------------------------------------------ динамики
    def _pump(self):
        if self.sink is None or self.sink_io is None:
            return
        ratio = self._ratio(self.out_fmt)
        queued = self.sink.bufferSize() - self.sink.bytesFree()
        while queued < PLAY_AHEAD * ratio:
            frames = []
            for p in list(self.peers.values()):
                if not p.started:
                    if len(p.q) >= 2:
                        p.started = True
                    else:
                        continue
                if not p.q:
                    p.started = False
                    continue
                pcm = p.q.popleft()
                if p.gain != 1.0:
                    pcm = audioop.mul(pcm, 2, p.gain)
                frames.append(pcm)
            mix = self._mix(frames) if frames and not self.deafened else b"\x00" * FRAME
            out = self._from_16k_mono(mix)
            n = self.sink_io.write(out)
            if n <= 0:
                break
            queued += n
        sp = self.speaking()
        if sp != self._speak_shown:
            self._speak_shown = sp
            self.speakingChanged.emit()

    def _mix(self, frames):
        """Несколько голосов сразу: запас по громкости и мягкий ограничитель вместо хрипа."""
        if len(frames) == 1:
            mix = frames[0]
        else:
            k = 1.0 / (1.0 + 0.35 * (len(frames) - 1))
            mix = audioop.mul(frames[0], 2, k)
            for f in frames[1:]:
                mix = audioop.add(mix, audioop.mul(f, 2, k), 2)
        peak = audioop.max(mix, 2)
        want = min(1.0, 26000.0 / peak) if peak else 1.0
        # атака сразу, отпускание плавно — громкость не «прыгает»
        self._limit = want if want < self._limit else self._limit + (want - self._limit) * 0.02
        return audioop.mul(mix, 2, self._limit) if self._limit < 0.999 else mix

    def _from_16k_mono(self, pcm):
        f = self.out_fmt
        if f.sampleRate() != RATE:
            pcm, self._rc_out = audioop.ratecv(pcm, 2, 1, RATE, f.sampleRate(), self._rc_out)
        if f.channelCount() == 2:
            pcm = audioop.tostereo(pcm, 2, 1, 1)
        return pcm

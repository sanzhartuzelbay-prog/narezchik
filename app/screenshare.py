"""
Демонстрация экрана.

Показывающий: ffmpeg (уже лежит в bin) снимает монитор через Desktop Duplication
(ddagrab, почти без нагрузки), жмёт в H.264 «без задержки» и отдаёт MPEG-TS в трубу;
мы режем поток на куски по 7 TS-пакетов и шлём узлу p2p — только тем, кто нажал «Смотреть».

Смотрящий: куски идут на локальный UDP-порт, их играет отдельный mpv (тот же libmpv,
что и в нарезке) в режиме низкой задержки. Потерянный пакет даёт полосы до следующего
ключевого кадра (раз в 2 секунды).
"""
import os
import socket
import subprocess
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QWidget

from .ffmpeg_tools import APP_DIR, _NO_WINDOW

FFMPEG = str(APP_DIR / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
CHUNK = 188 * 7

QUALITY = {                     # подпись → (высота, кадров в секунду, битрейт)
    "720p · 30 к/с": (720, 30, "2500k"),
    "1080p · 60 к/с": (1080, 60, "6000k"),
}
DEFAULT_QUALITY = "720p · 30 к/с"


class ScreenSender(QObject):
    stopped = Signal(str)            # причина остановки ("" — сами выключили)

    def __init__(self, node, parent=None):
        super().__init__(parent)
        self.node = node
        self.proc = None
        self._want = False
        self.local = None            # local(chunk) — показать свой стрим себе
        self.encoder = ""

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    def _cmds(self, monitor, quality):
        """Варианты по очереди: видеокарта NVIDIA → процессор → старый способ захвата."""
        h, fps, rate = QUALITY.get(quality, QUALITY[DEFAULT_QUALITY])
        scale = f"scale=-2:'min({h},ih)':flags=bicubic"
        common = ["-b:v", rate, "-maxrate", rate, "-bufsize", str(int(rate[:-1]) // 2) + "k",
                  "-g", str(fps * 2), "-bf", "0", "-f", "mpegts", "-muxdelay", "0", "-flush_packets", "1", "-"]
        nvenc = ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ull", "-rc", "cbr", "-zerolatency", "1"]
        x264 = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p"]
        dda = ["-f", "lavfi", "-i",
               f"ddagrab=output_idx={monitor}:framerate={fps},hwdownload,format=bgra,{scale},format=nv12"]
        gdi = ["-f", "gdigrab", "-framerate", str(fps), "-i", "desktop", "-vf", scale]
        base = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        return [("видеокарта", base + dda + nvenc + common),
                ("процессор", base + dda + x264 + common),
                ("процессор, GDI", base + gdi + x264 + common)]

    def start(self, monitor=0, quality=DEFAULT_QUALITY):
        self.stop()
        self._want = True
        self.node.share_label = quality.replace(" к/с", "")
        self._launch(self._cmds(monitor, quality))

    def _launch(self, variants):
        name, cmd = variants[0]
        self.encoder = name
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, bufsize=0)
        except OSError as e:
            self.proc = None
            self.stopped.emit(f"Не удалось запустить ffmpeg: {e}")
            return
        threading.Thread(target=self._pump, args=(self.proc, variants[1:]), daemon=True).start()

    def _pump(self, proc, rest):
        seq, sent = 0, 0
        buf = b""
        out = proc.stdout
        while True:
            data = out.read(CHUNK * 4)
            if not data:
                break
            buf += data
            while len(buf) >= CHUNK:
                chunk = buf[:CHUNK]
                buf = buf[CHUNK:]
                self.node.send_video(seq, chunk)
                loc = self.local
                if loc is not None:
                    loc(chunk)
                seq += 1
                sent += 1
        err = b""
        try:
            err = proc.stderr.read()[-400:]
        except Exception:
            pass
        if self.proc is not proc:
            return
        self.proc = None
        if self._want and sent == 0 and rest:      # этот способ не завёлся — следующий
            self._launch(rest)
            return
        if self._want:
            self._want = False
            self.stopped.emit("Показ экрана прервался: " + err.decode("utf-8", "replace").strip()[-200:])

    def stop(self):
        self._want = False
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass


class ScreenView(QWidget):
    """Окно с чужим экраном: свой маленький mpv, читающий локальный UDP-порт."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setStyleSheet("background:#000")
        self.setMinimumSize(320, 180)
        self._m = None
        self._port = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def _ensure(self):
        if self._m is not None:
            return True
        from .player import mpv
        if mpv is None:
            return False
        self._m = mpv.MPV(wid=str(int(self.winId())), profile="low-latency", untimed=True,
                          cache="no", idle="yes", osc=False, osd_level=0, hwdec="auto-safe",
                          input_default_bindings=False, input_vo_keyboard=False, keep_open="no",
                          demuxer_lavf_o="fflags=+nobuffer", audio="no", network_timeout=0)
        return True

    def play(self):
        if not self._ensure():
            return False
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        self._port = s.getsockname()[1]
        s.close()
        self._m.play(f"udp://127.0.0.1:{self._port}?fifo_size=1000000&overrun_nonfatal=1")
        return True

    def feed(self, chunk):
        """Из сетевого потока: кусок MPEG-TS."""
        if self._port:
            try:
                self._sock.sendto(chunk, ("127.0.0.1", self._port))
            except OSError:
                pass

    def stop(self):
        self._port = 0
        if self._m is not None:
            try:
                self._m.command("stop")
            except Exception:
                pass

    def shutdown(self):
        self.stop()
        if self._m is not None:
            try:
                self._m.terminate()
            except Exception:
                pass
            self._m = None

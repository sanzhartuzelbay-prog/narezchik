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

QUALITY = {
    "720p · 15 к/с": (1280, 15, "1500k"),
    "1080p · 30 к/с": (1920, 30, "4000k"),
    "480p · 10 к/с (слабый интернет)": (854, 10, "700k"),
}


class ScreenSender(QObject):
    stopped = Signal(str)            # причина остановки ("" — сами выключили)

    def __init__(self, node, parent=None):
        super().__init__(parent)
        self.node = node
        self.proc = None
        self._want = False

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    def _cmd(self, monitor, quality, dda=True):
        width, fps, rate = QUALITY.get(quality, QUALITY["720p · 15 к/с"])
        scale = f"scale='min({width},iw)':-2"
        enc = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
               "-b:v", rate, "-maxrate", rate, "-bufsize", rate, "-g", str(fps * 2),
               "-pix_fmt", "yuv420p", "-f", "mpegts", "-muxdelay", "0", "-flush_packets", "1", "-"]
        if dda:
            src = ["-f", "lavfi", "-i",
                   f"ddagrab=output_idx={monitor}:framerate={fps},hwdownload,format=bgra,{scale},format=yuv420p"]
        else:
            src = ["-f", "gdigrab", "-framerate", str(fps), "-i", "desktop", "-vf", scale]
        return [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"] + src + enc

    def start(self, monitor=0, quality="720p · 15 к/с"):
        self.stop()
        self._want = True
        self._launch(self._cmd(monitor, quality, True), fallback=self._cmd(monitor, quality, False))

    def _launch(self, cmd, fallback=None):
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, bufsize=0)
        except OSError as e:
            self.proc = None
            self.stopped.emit(f"Не удалось запустить ffmpeg: {e}")
            return
        threading.Thread(target=self._pump, args=(self.proc, fallback), daemon=True).start()

    def _pump(self, proc, fallback):
        seq, sent = 0, 0
        buf = b""
        out = proc.stdout
        while True:
            data = out.read(CHUNK * 4)
            if not data:
                break
            buf += data
            while len(buf) >= CHUNK:
                self.node.send_video(seq, buf[:CHUNK])
                buf = buf[CHUNK:]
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
        if self._want and sent == 0 and fallback:      # ddagrab не завёлся — снимаем через GDI
            self._launch(fallback)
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

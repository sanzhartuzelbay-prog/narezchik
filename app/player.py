"""
ПЛЕЕР на основе mpv (libmpv). mpv открывает почти любые форматы и умеет
переходить точно на кадр (в отличие от стандартного плеера Qt, который в
TS-файлах прыгает к ключевым кадрам).

На Windows нужен файл libmpv-2.dll в папке bin (его скачивает run.bat).
"""
import os
import sys
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QWidget

from .ffmpeg_tools import APP_DIR

_BIN = str(APP_DIR / "bin")
os.environ["PATH"] = _BIN + os.pathsep + os.environ.get("PATH", "")
if sys.platform == "win32" and os.path.isdir(_BIN):
    os.add_dll_directory(_BIN)

try:
    import mpv  # python-mpv
    MPV_ERROR = None
except Exception as e:  # noqa
    mpv = None
    MPV_ERROR = str(e)


class VideoPlayer(QWidget):
    """
    Виджет с видео. Все времена — секунды в шкале mpv
    (MainWindow сам пересчитывает их во время движка нарезки).
    """
    positionChanged = Signal(float)
    durationChanged = Signal(float)
    pausedChanged = Signal(bool)
    fileLoaded = Signal()
    wheelStep = Signal(int)       # колесо мыши над видео: -1 вверх, +1 вниз
    clicked = Signal()            # щелчок по видео
    _seekFinished = Signal()      # внутренний: из потока mpv в главный поток

    def __init__(self, parent=None, embed=True):
        super().__init__(parent)
        if mpv is None:
            raise RuntimeError(
                "Не удалось загрузить mpv (libmpv-2.dll). Запустите run.bat — "
                f"он скачает его в папку bin.\n\nПодробности: {MPV_ERROR}")
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setStyleSheet("background:#000")
        self.setMinimumSize(320, 180)

        opts = dict(
            keep_open="yes",          # в конце файла — пауза, а не закрытие
            pause=True,
            idle="yes",
            hr_seek="yes",            # точный переход на кадр
            hr_seek_demuxer_offset=3, # для TS и др. форматов с неточной перемоткой
            input_default_bindings=False,
            input_vo_keyboard=False,  # клавиатуру обрабатывает наше окно
            osc=False,
            osd_level=0,
            sid="no",                 # субтитры в плеере не показываем
            hwdec="auto-safe",
            volume=80,
        )
        if embed:
            opts["wid"] = str(int(self.winId()))
        else:  # для тестов без экрана
            opts["vo"] = "null"
            opts["ao"] = "null"
        self._m = mpv.MPV(**opts)

        # --- переходы без очереди (см. seek / scrub) ---
        self._seek_busy = False      # плеер ещё выполняет предыдущий переход
        self._seek_issued = 0.0
        self._seek_exact = True
        self._seek_pending = None    # (время, точно) — последний запрошенный переход
        self._seek_done = False      # mpv сообщил, что переход закончен
        self.slow_exact = False      # точный переход медленный (тяжёлый файл)
        self._last_scrub = None
        self._scrub_timer = QTimer(self)
        self._scrub_timer.setSingleShot(True)
        self._scrub_timer.setInterval(120)
        self._scrub_timer.timeout.connect(self._scrub_settle)

        self._seekFinished.connect(self._check_seek)   # Qt доставит в главный поток

        # Мышь над видео получает окно mpv, а не Qt — поэтому колесо и щелчок
        # ловим привязками mpv и передаём в главный поток сигналами.
        try:
            self._m.on_key_press("WHEEL_UP", repetition=True)(lambda: self.wheelStep.emit(-1))
            self._m.on_key_press("WHEEL_DOWN", repetition=True)(lambda: self.wheelStep.emit(1))
            self._m.on_key_press("MBTN_LEFT")(lambda: self.clicked.emit())
        except Exception:
            pass

        @self._m.event_callback("playback-restart")
        def _on_restart(_event):
            self._seek_done = True    # вызывается из потока mpv
            self._seekFinished.emit()

        self._last_pos = None
        self._last_dur = None
        self._last_pause = None
        self._loading = False
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    # ---------------- управление ----------------
    def load(self, path):
        self._loading = True
        self._last_dur = None
        self._m.pause = True
        self._m.play(str(path))

    def play(self):
        self._m.pause = False

    def pause(self):
        self._m.pause = True

    def toggle(self):
        self._m.pause = not self._m.pause

    def is_paused(self):
        return bool(self._m.pause)

    # Переходы. Плееру отправляется только ПОСЛЕДНИЙ запрошенный переход и только
    # когда он закончил предыдущий — так нет очереди и картинка успевает за мышью.
    def seek(self, t, exact=True):
        self._scrub_timer.stop()
        self._last_scrub = None
        self._seek_pending = (max(0.0, t), exact)
        self._kick()

    def scrub(self, t):
        """Переход, пока тянут мышью по таймлайну."""
        self.pause()
        self._last_scrub = max(0.0, t)
        # точно до кадра, если файл это позволяет; иначе пока тянут — по ключевым кадрам
        self._seek_pending = (self._last_scrub, not self.slow_exact)
        self._kick()
        self._scrub_timer.start()     # мышь остановилась -> точный кадр

    def _scrub_settle(self):
        if self._last_scrub is not None and self.slow_exact:
            self.seek(self._last_scrub, exact=True)

    def seek_busy(self):
        return self._seek_busy or self._seek_pending is not None

    def _kick(self):
        if self._seek_busy or self._seek_pending is None:
            return
        t, exact = self._seek_pending
        self._seek_pending = None
        self._seek_done = False
        try:
            self._m.seek(t, "absolute", "exact" if exact else "keyframes")
        except Exception:
            return  # файл ещё не загружен
        self._seek_busy = True
        self._seek_exact = exact
        self._seek_issued = time.monotonic()

    def _check_seek(self):
        if not self._seek_busy:
            return
        took = time.monotonic() - self._seek_issued
        if self._seek_done or took > 3.0:
            self._seek_busy = False
            if self._seek_exact and self._seek_done:
                self.slow_exact = took > 0.6   # точный переход дольше 0.6 с — файл тяжёлый
            self._kick()

    def frame_step(self, n):
        """Шаг на n кадров (n < 0 — назад). Ставит на паузу."""
        cmd = "frame-step" if n > 0 else "frame-back-step"
        for _ in range(abs(n)):
            try:
                self._m.command(cmd)
            except Exception:
                break

    def position(self):
        return self._m.time_pos or 0.0

    def duration(self):
        return self._m.duration or 0.0

    def start_time(self):
        """Абсолютное время, которое mpv считает нулём."""
        try:
            return float(self._m._get_property("demuxer-start-time") or 0.0)
        except Exception:
            return 0.0

    def set_volume(self, v):
        self._m.volume = v

    def audio_tracks(self):
        return [t for t in (self._m.track_list or []) if t.get("type") == "audio"]

    def set_audio_track(self, track_id):
        self._m.aid = track_id

    def shutdown(self):
        self._timer.stop()
        try:
            self._m.terminate()
        except Exception:
            pass

    def wheelEvent(self, e):
        # запасной путь: если колесо дошло до самого виджета (например, до загрузки фильма)
        d = e.angleDelta().y()
        if d:
            self.wheelStep.emit(-1 if d > 0 else 1)

    # ---------------- опрос состояния ----------------
    def _poll(self):
        self._check_seek()
        try:
            pos = self._m.time_pos
            dur = self._m.duration
            paused = bool(self._m.pause)
        except Exception:
            return
        if dur and dur != self._last_dur:
            self._last_dur = dur
            self.durationChanged.emit(dur)
            if self._loading:
                self._loading = False
                self.fileLoaded.emit()
        if pos is not None and pos != self._last_pos:
            self._last_pos = pos
            self.positionChanged.emit(pos)
        if paused != self._last_pause:
            self._last_pause = paused
            self.pausedChanged.emit(paused)

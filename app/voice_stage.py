"""
Голосовой экран в духе Discord: плитки участников (аватарка на цветном фоне, ник,
зелёная рамка у говорящего), плитки стримов («Смотреть стрим» / живое видео),
свой стрим тоже виден, внизу — панель: микрофон, звук, показать экран, выйти.

Видео стримов играет mpv в нативных окнах, поэтому плитки никогда не переносятся
к другому родителю: при перестройке сетки они только переставляются в той же раскладке.
"""
import math

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy,
                               QToolButton, QVBoxLayout, QWidget)

from . import theme

C = theme.C
GREEN = "#3ba55d"
RED = "#da373c"

CHIP = ("QLabel{background:rgba(0,0,0,150); color:#ffffff; border-radius:6px; padding:3px 8px;"
        " font-weight:600}")
BADGE = ("QLabel{background:#da373c; color:white; border-radius:4px; padding:2px 6px;"
         " font-size:11px; font-weight:700}")
QBADGE = ("QLabel{background:rgba(0,0,0,170); color:white; border-radius:4px; padding:2px 6px;"
          " font-size:11px; font-weight:700}")


def _tile_color(avatar_path, fallback):
    """Фон плитки — средний цвет аватарки, чуть приглушённый (как в Discord)."""
    if avatar_path:
        img = QImage(str(avatar_path))
        if not img.isNull():
            c = QColor(img.scaled(1, 1, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).pixel(0, 0))
            h, s, v, _ = c.getHsv()
            return QColor.fromHsv(max(h, 0), min(s, 140), max(70, min(v, 200))).name()
    c = QColor(fallback)
    h, s, v, _ = c.getHsv()
    return QColor.fromHsv(max(h, 0), min(s, 120), 95).name()


class Tile(QFrame):
    doubleClicked = Signal(str)

    def __init__(self, key, parent=None):
        super().__init__(parent)
        self.key = key
        self.setObjectName("tile")
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._bg = "#2b2d31"
        self._speaking = False

    def _style(self):
        border = f"2px solid {GREEN}" if self._speaking else "2px solid transparent"
        self.setStyleSheet(f"QFrame#tile{{background:{self._bg}; border-radius:10px; border:{border}}}")

    def set_speaking(self, on):
        if on != self._speaking:
            self._speaking = on
            self._style()

    def mouseDoubleClickEvent(self, e):
        self.doubleClicked.emit(self.key)
        super().mouseDoubleClickEvent(e)


class UserTile(Tile):
    def __init__(self, key, parent=None):
        super().__init__(key, parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.addStretch(1)
        self.pic = QLabel()
        self.pic.setAlignment(Qt.AlignCenter)
        self.pic.setStyleSheet("background:transparent")
        lay.addWidget(self.pic, 0, Qt.AlignCenter)
        lay.addStretch(1)
        bottom = QHBoxLayout()
        self.name = QLabel()
        self.name.setStyleSheet(CHIP)
        bottom.addWidget(self.name, 0, Qt.AlignLeft | Qt.AlignBottom)
        bottom.addStretch(1)
        self.mute = QLabel("🔇")
        self.mute.setStyleSheet(CHIP)
        bottom.addWidget(self.mute, 0, Qt.AlignRight | Qt.AlignBottom)
        lay.addLayout(bottom)
        self._sig = None

    def update_user(self, name, pixmap_fn, avatar_path, fallback_color, muted, speaking):
        sig = (name, str(avatar_path), muted)
        if sig != self._sig:
            self._sig = sig
            self.name.setText(name)
            self.mute.setVisible(muted)
            self._bg = _tile_color(avatar_path, fallback_color)
            self._style()
        side = max(48, min(96, int(self.height() * 0.42)))
        if self.pic.property("side") != side or self.pic.property("sig") != sig:
            self.pic.setPixmap(pixmap_fn(side))
            self.pic.setProperty("side", side)
            self.pic.setProperty("sig", sig)
        self.set_speaking(speaking)


class StreamTile(Tile):
    """Стрим: до просмотра — кнопка «Смотреть стрим», при просмотре — видео mpv."""
    watchClicked = Signal(str)
    stopClicked = Signal(str)
    fullClicked = Signal(str)

    def __init__(self, key, own=False, parent=None):
        super().__init__(key, parent)
        self._bg = "#1e1f22"
        self._style()
        self.own = own
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)
        self.view = None
        self.placeholder = QWidget()
        self.placeholder.setStyleSheet("background:transparent")
        pv = QHBoxLayout(self.placeholder)
        pv.addStretch(1)
        self.watch_btn = QPushButton("Смотреть стрим")
        self.watch_btn.setStyleSheet("QPushButton{background:#4e5058; color:white; border:none; border-radius:6px;"
                                     " padding:8px 16px; font-weight:600} QPushButton:hover{background:#6d6f78}")
        self.watch_btn.clicked.connect(lambda: self.watchClicked.emit(self.key))
        pv.addWidget(self.watch_btn)
        pv.addStretch(1)
        lay.addWidget(self.placeholder, 1)
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 0, 4, 2)
        self.name = QLabel()
        self.name.setStyleSheet(CHIP)
        bar.addWidget(self.name)
        bar.addStretch(1)
        self.quality = QLabel()
        self.quality.setStyleSheet(QBADGE)
        bar.addWidget(self.quality)
        self.live = QLabel("В ЭФИРЕ")
        self.live.setStyleSheet(BADGE)
        bar.addWidget(self.live)
        self.full_btn = self._small("⛶", "Во весь экран (Esc — назад)")
        self.full_btn.clicked.connect(lambda: self.fullClicked.emit(self.key))
        bar.addWidget(self.full_btn)
        self.stop_btn = self._small("✕", "Перестать смотреть")
        self.stop_btn.clicked.connect(lambda: self.stopClicked.emit(self.key))
        bar.addWidget(self.stop_btn)
        lay.addLayout(bar)
        self.set_watching(False)

    @staticmethod
    def _small(text, tip):
        b = QToolButton()
        b.setText(text)
        b.setToolTip(tip)
        b.setAutoRaise(True)
        b.setStyleSheet("QToolButton{color:white; background:rgba(0,0,0,150); border-radius:4px; padding:2px 6px}")
        return b

    def ensure_view(self):
        if self.view is None:
            from .screenshare import ScreenView
            self.view = ScreenView(self)
            self.layout().insertWidget(0, self.view, 1)
        return self.view

    def set_watching(self, on):
        self.placeholder.setVisible(not on)
        if self.view is not None:
            self.view.setVisible(on)
        self.full_btn.setVisible(on)
        self.stop_btn.setVisible(on and not self.own)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        narrow = self.width() < 280
        self.quality.setVisible(bool(self.quality.text()) and not narrow)
        self.name.setMaximumWidth(max(60, self.width() // 3))

    def set_info(self, name, quality):
        self.name.setText(("🖥 " + name) if name else "🖥")
        self.quality.setText(quality.upper().replace(" · ", " ") + " К/С" if quality else "")
        self.quality.setVisible(bool(quality))

    def shutdown(self):
        if self.view is not None:
            self.view.shutdown()


class Stage(QWidget):
    """Сетка плиток + нижняя панель управления."""
    micToggled = Signal(bool)          # True — микрофон выключен
    deafToggled = Signal(bool)
    shareRequested = Signal(int, str)  # монитор, качество
    shareStop = Signal()
    leave = Signal()
    watch = Signal(str)                # peer_id
    unwatch = Signal(str)
    devices = Signal()
    fullRequested = Signal(str)        # стрим во весь монитор

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("Stage{background:#000000}")
        self.setAttribute(Qt.WA_StyledBackground, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 10)
        self.title = QLabel()
        self.title.setStyleSheet("color:#dbdee1; font-weight:600; font-size:14px; background:transparent")
        root.addWidget(self.title)
        self.area = QWidget()
        self.area.setStyleSheet("background:transparent")
        self.grid = QGridLayout(self.area)
        self.grid.setSpacing(8)
        self.grid.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.area, 1)
        root.addLayout(self._controls())
        self.tiles = {}                # key -> Tile ("u:<pid>", "s:<pid>")
        self.order = []
        self.focus = None

    # ------------------------------------------------ панель
    def _round(self, text, tip, checkable=False, danger=False):
        b = QPushButton(text)
        b.setToolTip(tip)
        b.setCheckable(checkable)
        b.setFixedSize(QSize(56 if danger else 48, 40))
        base = RED if danger else "#2b2d31"
        hover = "#a12d2f" if danger else "#3f4147"
        b.setStyleSheet(f"QPushButton{{background:{base}; color:white; border:none; border-radius:10px;"
                        f" font-size:17px}} QPushButton:hover{{background:{hover}}}"
                        f" QPushButton:checked{{background:#f2f3f5; color:{RED}}}")
        return b

    def _controls(self):
        row = QHBoxLayout()
        row.addStretch(1)
        self.mic = self._round("🎙", "Выключить микрофон", checkable=True)
        self.mic.toggled.connect(self._mic)
        row.addWidget(self.mic)
        self.deaf = self._round("🎧", "Выключить звук", checkable=True)
        self.deaf.toggled.connect(self._deaf)
        row.addWidget(self.deaf)
        row.addSpacing(10)
        self.share = self._round("🖥", "Показать экран")
        self.share.clicked.connect(self._share_menu)
        row.addWidget(self.share)
        dev = self._round("⚙", "Микрофон и динамики")
        dev.clicked.connect(self.devices.emit)
        row.addWidget(dev)
        row.addSpacing(10)
        bye = self._round("📞", "Выйти из голоса", danger=True)
        bye.clicked.connect(self.leave.emit)
        row.addWidget(bye)
        row.addStretch(1)
        self.sharing = False
        return row

    def _mic(self, on):
        self.mic.setText("🔇" if on else "🎙")
        self.mic.setToolTip("Включить микрофон" if on else "Выключить микрофон")
        self.micToggled.emit(on)

    def _deaf(self, on):
        self.deaf.setToolTip("Включить звук" if on else "Выключить звук")
        self.deafToggled.emit(on)

    def _share_menu(self):
        if self.sharing:
            self.shareStop.emit()
            return
        from .screenshare import QUALITY
        m = QMenu(self)
        screens = QGuiApplication.screens()
        for q in QUALITY:
            sub = m.addMenu(q) if len(screens) > 1 else None
            for i, s in enumerate(screens):
                g = s.geometry()
                dpr = s.devicePixelRatio()
                title = f"Экран {i + 1} · {int(g.width() * dpr)}×{int(g.height() * dpr)}"
                if sub is None:
                    a = m.addAction(f"Показать экран — {q}")
                else:
                    a = sub.addAction(title)
                a.triggered.connect(lambda *_, i=i, q=q: self.shareRequested.emit(i, q))
        m.exec(self.share.mapToGlobal(QPoint(0, -m.sizeHint().height() - 4)))

    def set_sharing(self, on):
        self.sharing = on
        self.share.setText("⏹" if on else "🖥")
        self.share.setToolTip("Остановить показ экрана" if on else "Показать экран")
        self.share.setStyleSheet(self.share.styleSheet().replace("#2b2d31", GREEN) if on
                                 else self.share.styleSheet().replace(GREEN, "#2b2d31"))

    # ------------------------------------------------ плитки
    def sync(self, items):
        """
        items — список словарей в нужном порядке:
          {"key": "u:<pid>", "kind": "user", "name", "pixmap" (fn(side)), "avatar", "color", "muted", "speaking"}
          {"key": "s:<pid>", "kind": "stream", "name", "quality", "own", "watching", "pid"}
        Плитки создаются и удаляются только по необходимости.
        """
        keys = [it["key"] for it in items]
        for k in list(self.tiles):
            if k not in keys:
                t = self.tiles.pop(k)
                self.grid.removeWidget(t)
                if isinstance(t, StreamTile):
                    t.shutdown()
                t.deleteLater()
                if self.focus == k:
                    self.focus = None
        for it in items:
            t = self.tiles.get(it["key"])
            if t is None:
                if it["kind"] == "user":
                    t = UserTile(it["key"], self.area)
                else:
                    t = StreamTile(it["key"], own=it.get("own", False), parent=self.area)
                    t.watchClicked.connect(lambda k: self.watch.emit(k[2:]))
                    t.stopClicked.connect(lambda k: self.unwatch.emit(k[2:]))
                    t.fullClicked.connect(self.fullRequested.emit)
                t.doubleClicked.connect(self.toggle_focus)
                self.tiles[it["key"]] = t
            if it["kind"] == "user":
                t.update_user(it["name"], it["pixmap"], it["avatar"], it["color"], it["muted"], it["speaking"])
            else:
                t.set_info(it["name"], it.get("quality", ""))
        changed = keys != self.order
        self.order = keys
        if changed:
            self.relayout()

    def stream_tile(self, pid):
        return self.tiles.get("s:" + pid)

    def toggle_focus(self, key):
        self.focus = None if self.focus == key else key
        self.relayout()
        self.window().setFocus()

    def relayout(self):
        while self.grid.count():
            self.grid.takeAt(0)
        keys = [self.focus] if self.focus in self.tiles else self.order
        for k, t in self.tiles.items():
            t.setVisible(k in keys)
        n = len(keys)
        if not n:
            return
        W, H = max(200, self.area.width()), max(120, self.area.height())
        best = None
        for cols in range(1, n + 1):        # подбираем колонки, чтобы плитки были крупнее
            rows = math.ceil(n / cols)
            w = (W - 8 * (cols - 1)) / cols
            h = w * 9 / 16
            if h * rows + 8 * (rows - 1) > H:
                h = (H - 8 * (rows - 1)) / rows
                w = h * 16 / 9
            if best is None or w > best[0]:
                best = (w, h, cols)
        w, h, cols = best
        for i, k in enumerate(keys):
            t = self.tiles[k]
            t.setFixedSize(int(w), int(h))
            r, c = divmod(i, cols)
            # последний неполный ряд — по центру, как в Discord
            last = math.ceil(n / cols) - 1
            in_last = n - last * cols
            if r == last and in_last < cols:
                self.grid.addWidget(t, r, c * 2 + (cols - in_last), 1, 2, Qt.AlignCenter)
            else:
                self.grid.addWidget(t, r, c * 2, 1, 2, Qt.AlignCenter)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.relayout()

    def shutdown(self):
        for t in self.tiles.values():
            if isinstance(t, StreamTile):
                t.shutdown()

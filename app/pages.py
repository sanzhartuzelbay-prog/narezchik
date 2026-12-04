"""
Вкладки в главном окне: «Нарезка» (F8) и другие страницы — «Чат» (F12) и страницы
личных дополнений (плагины берут готовую полоску из main._claude_pages).

Экран нарезки НЕ переносится к другому родителю (окно mpv при этом погибло бы):
страницы кладутся рядом с ним в тот же layout, переключение прячет одно и показывает
другое. Всё, что идёт на скрытой странице (звонок, скачивание, таймеры), продолжает работать.
"""
import os
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QButtonGroup, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from . import theme

LOG = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "pages.log"


def _log():
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + "\n")
    except OSError:
        pass


class _KeysGate:
    """Горячие клавиши экрана нарезки работают, только когда открыта «Нарезка»."""

    def __init__(self, pages, win):
        self._pages, self._win = pages, win

    def isActiveWindow(self):
        return self._pages.cur == "main" and self._win.isActiveWindow()

    def __getattr__(self, name):
        return getattr(self._win, name)


class Pages(QObject):
    STYLE = ("QPushButton{{padding:5px 16px; border:none; border-radius:6px; background:transparent;"
             " color:{text2}; font-weight:600}}"
             "QPushButton:hover{{background:{hover}; color:{text}}}"
             "QPushButton:checked{{background:{accent}; color:white}}").format(**theme.C)

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.cur = "main"
        self.closed = False
        self._menu = None
        self.locked = set()                   # вкладки, закрытые без разрешения (см. lock)
        central = main.centralWidget()
        lay = central.layout() if central is not None else None
        if lay is None:                       # запасной путь: свой контейнер вокруг
            old = main.takeCentralWidget()
            central = QWidget()
            lay = QVBoxLayout(central)
            lay.setContentsMargins(0, 0, 0, 0)
            if old is not None:
                lay.addWidget(old, 1)
            main.setCentralWidget(central)
        self.central, self.lay = central, lay
        banner = getattr(main, "upd_banner", None)   # полоска обновления — на всех вкладках
        base = []
        for i in range(lay.count()):
            w = lay.itemAt(i).widget()
            if w is not None and w is not banner:
                base.append(w)
        self.bar = QWidget()
        self.bar_lay = QHBoxLayout(self.bar)
        self.bar_lay.setContentsMargins(0, 0, 0, 4)
        self.bar_lay.setSpacing(4)
        self.bar_lay.addStretch(1)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        lay.insertWidget(0, self.bar)
        self.entries = []
        self._add_entry("main", "Нарезка", None, 0, base)
        self.show("main")
        hk = getattr(main, "hotkeys", None)
        if hk is not None and hasattr(hk, "window") and not isinstance(hk.window, _KeysGate):
            hk.window = _KeysGate(self, hk.window)
        act = QAction("Нарезка", main)
        act.setShortcut("F8")
        act.triggered.connect(lambda *_: self.show("main"))
        main.addAction(act)
        self.main_action = act
        main.installEventFilter(self)
        QApplication.instance().aboutToQuit.connect(self.close_pages)

    # ---------------------------------------------------- вкладки
    def _add_entry(self, key, title, factory, order, widgets=None):
        b = QPushButton(title)
        b.setCheckable(True)
        b.setFocusPolicy(Qt.NoFocus)
        b.setStyleSheet(self.STYLE)
        b.clicked.connect(lambda *_, k=key: self.show(k))
        self.group.addButton(b)
        e = {"key": key, "title": title, "factory": factory, "order": order,
             "widgets": widgets, "btn": b}
        pos = sum(1 for x in self.entries if x["order"] <= order)
        self.entries.insert(pos, e)
        self.bar_lay.insertWidget(pos, b)
        return e

    def _entry(self, key):
        return next((e for e in self.entries if e["key"] == key), None)

    def add(self, key, title, factory, order=50, tip=""):
        """factory() создаёт страницу при первом открытии."""
        e = self._entry(key)
        if e is None:
            e = self._add_entry(key, title, factory, order)
        if tip:
            e["btn"].setToolTip(tip)
        return e

    def set_title(self, key, title):
        e = self._entry(key)
        if e is not None and e["btn"].text() != title:
            e["btn"].setText(title)

    def widget(self, key):
        e = self._entry(key)
        return (e["widgets"] or [None])[0] if e and key != "main" else None

    def menu(self):
        """Меню «Claude» для личных дополнений (команды тоже переключают вкладки)."""
        if self._menu is None:
            holder = getattr(self.main, "_claude_menu", None)
            m = getattr(holder, "menu", None)
            if m is None:
                m = self.main.menuBar().addMenu("Claude")
            m.addAction(self.main_action)
            m.addSeparator()
            self._menu = m
        return self._menu

    def add_action(self, act, order=50):
        m = self.menu()
        act.setProperty("claude_order", order)
        before = next((a for a in m.actions() if (a.property("claude_order") or 0) > order), None)
        if before is None:
            m.addAction(act)
        else:
            m.insertAction(before, act)

    def show(self, key):
        try:
            e = self._entry(key)
            if e is None or key in self.locked:
                return None
            if e["widgets"] is None:          # первое открытие — создаём страницу
                w = e["factory"]()
                w.hide()
                self.lay.addWidget(w, 1)
                e["widgets"] = [w]
            if key != "main" and self.cur == "main":
                try:                         # видео нарезки не играет за другой вкладкой
                    if not self.main.video.is_paused():
                        self.main.video.pause()
                except Exception:
                    pass
            for x in self.entries:            # сначала прячем, потом показываем
                if x is not e:
                    for w in x["widgets"] or []:
                        w.hide()
            for w in e["widgets"]:
                w.show()
            e["btn"].setChecked(True)
            self.cur = key
            if key == "main":
                try:
                    self.main.video.setFocus()
                except Exception:
                    pass
            else:
                e["widgets"][0].setFocus()
            if self.main.isMinimized():
                self.main.showNormal()
            return e["widgets"][0] if key != "main" else None
        except Exception:
            _log()
            return None

    def lock(self, key, locked, fallback="chat"):
        """Спрятать вкладку (нет разрешения) или вернуть её."""
        e = self._entry(key)
        if e is None:
            return
        if locked:
            self.locked.add(key)
            e["btn"].hide()
            if self.cur == key:
                self.show(fallback)
            for w in e["widgets"] or []:
                w.hide()
        else:
            self.locked.discard(key)
            e["btn"].show()

    # ---------------------------------------------------- закрытие программы
    def eventFilter(self, obj, ev):
        if obj is self.main and ev.type() == QEvent.Close:
            QTimer.singleShot(0, self._main_closed)
        return False

    def _main_closed(self):
        if not self.main.isVisible():
            self.close_pages()

    def close_pages(self):
        """Нарезчик закрывается — у каждой страницы срабатывает closeEvent."""
        if self.closed:
            return
        self.closed = True
        for e in self.entries:
            if e["key"] == "main":
                continue
            for w in e["widgets"] or []:
                try:
                    w.close()
                except Exception:
                    _log()


def pages(main):
    pg = getattr(main, "_claude_pages", None)
    if pg is None:
        pg = Pages(main)
        main._claude_pages = pg
    return pg

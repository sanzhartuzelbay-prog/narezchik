"""
Вкладка «Чат» (F12): комнаты, сообщения, голосовой канал и демонстрация экрана —
как в Discord, но без сервера: каждый Нарезчик — узел сети (см. p2p.py).

Узел запускается вместе с программой (сообщения приходят, даже если вкладка не открыта),
сама страница создаётся при первом открытии.
"""
import random
import time

import base64
import hashlib

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QGuiApplication, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton, QSplitter,
                               QStackedWidget, QTextBrowser, QToolButton, QVBoxLayout, QWidget)

from . import access as acc
from . import p2p, theme
from .pages import pages

C = theme.C
NAME_COLORS = ["#8ab4ff", "#6fd08c", "#f0c060", "#b48cff", "#ff8fa3", "#5fd3d3", "#ffa25f", "#c3e88d"]
WORDS = ["лис", "кит", "сова", "волна", "кадр", "кино", "луна", "гром", "клён", "орёл", "мята", "пиксель",
         "дракон", "комета", "ветер", "сокол", "рысь", "искра", "туман", "барс"]


def esc(s):
    """Свой экранировщик: в собранной программе нет модуля html."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("\n", "<br>"))


def avatar_file(h):
    return p2p.DATA_DIR / "avatars" / f"{h}.jpg"


def avatar_pixmap(h, pid, name, size=28):
    """Круглая аватарка; нет картинки — кружок с первой буквой ника."""
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    path = QPainterPath()
    path.addEllipse(0, 0, size * 2, size * 2)
    p.setClipPath(path)
    src = QPixmap(str(avatar_file(h))) if h else QPixmap()
    if not src.isNull():
        p.drawPixmap(pm.rect(), src)
    else:
        p.fillRect(pm.rect(), QColor(_color(pid)))
        f = QFont(theme.FONT_FAMILY)
        f.setPixelSize(int(size * 1.05))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#15181e"))
        p.drawText(pm.rect(), Qt.AlignCenter, (name or "?").strip()[:1].upper() or "?")
    p.end()
    pm.setDevicePixelRatio(2)
    return pm


def avatar_icon(h, pid, name):
    return QIcon(avatar_pixmap(h, pid, name))


def pick_avatar(parent):
    path, _ = QFileDialog.getOpenFileName(parent, "Аватарка", "", "Картинки (*.png *.jpg *.jpeg *.webp *.bmp *.gif)")
    return path


def _color(pid):
    return NAME_COLORS[int(pid[:4] or "0", 16) % len(NAME_COLORS)] if pid else C["text2"]


def _btn(text, kind=None, tip="", checkable=False):
    b = QPushButton(text)
    if kind:
        b.setProperty("kind", kind)
    if tip:
        b.setToolTip(tip)
    b.setCheckable(checkable)
    return b


def _label(text, role=None):
    lab = QLabel(text)
    if role:
        lab.setProperty("role", role)
    return lab


# ====================================================================== логика
class ChatController(QObject):
    netEvent = Signal(str, str, object)       # из сетевого потока → в главный
    customEvent = Signal(str, object, str, bool)
    accessChanged = Signal()

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.page = None
        self.unread = 0
        self.node = p2p.Node(on_event=lambda k, r, d: self.netEvent.emit(k, r or "", d),
                             on_audio=self._on_audio, on_video=self._on_video)
        from .voice import VoiceEngine
        from .screenshare import ScreenSender
        self.voice = VoiceEngine(self.node, self)
        self.sender = ScreenSender(self.node, self)
        self.views = {}                       # peer_id -> ScreenView (чьи стримы смотрим, и свой)
        self.voice_code = None
        self.netEvent.connect(self._on_net)
        # --- ник, аватарка и разрешение на нарезку
        self.access = acc.Access(self.node.pid)
        self.av_parts = {}                    # hash -> {i: bytes}, сборка чужих аватарок
        self.av_asked = {}                    # hash -> когда просили
        self.node.hello_extra = self._hello_extra
        self.node.on_custom = lambda r, m, pid, new: self.customEvent.emit(r, m, pid, new)
        self.customEvent.connect(self._on_custom)
        self.node.start()
        self.watch_timer = QTimer(self)
        self.watch_timer.setInterval(4000)
        self.watch_timer.timeout.connect(self.node.refresh_watch)
        self.watch_timer.start()
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    # -------------------------------------------- профиль
    @property
    def registered(self):
        return bool(self.node.cfg.get("registered"))

    def register(self, name, avatar_path=None):
        """Первый вход: ник (и аватарка)."""
        if avatar_path:
            self.set_avatar(avatar_path)
        self.node.cfg["registered"] = True
        self.node.set_name(name)
        self.node.save_cfg()
        self.node.broadcast_hello()
        self.access_changed()

    def set_avatar(self, path):
        """Картинку → квадрат 96×96 JPEG (несколько КБ) в chat/avatars/<hash>.jpg."""
        from PySide6.QtCore import QBuffer, QByteArray, QIODevice
        from PySide6.QtGui import QImage
        img = QImage(path)
        if img.isNull():
            return False
        side = min(img.width(), img.height())
        img = img.copy((img.width() - side) // 2, (img.height() - side) // 2, side, side)
        img = img.scaled(96, 96, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "JPG", 82)
        data = bytes(ba)
        h = hashlib.sha1(data).hexdigest()[:12]
        f = avatar_file(h)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        self.node.cfg["avatar"] = h
        self.node.save_cfg()
        self.node.broadcast_hello()
        self.accessChanged.emit()
        return True

    @property
    def my_avatar(self):
        return self.node.cfg.get("avatar") or ""

    def _hello_extra(self):
        out = {}
        if self.my_avatar:
            out["av"] = self.my_avatar
        if self.access.is_owner:
            out["own"] = True
        return out

    # -------------------------------------------- доступ к нарезке
    def _send_docs(self, room, pid, docs):
        for i in range(0, len(docs), 4):
            obj = {"t": "acl", "docs": docs[i:i + 4]}
            if pid:
                self.node.send_to(room, pid, obj)
            else:
                self.node.send_all(room, obj)

    def _on_custom(self, room, m, pid, new):
        t = m.get("t")
        if t == "hello":
            if new and room == p2p.LOBBY:
                self._send_docs(room, pid, self.access.shared_docs())
            if self.access.is_owner:
                self.access.remember_user(pid, str(m.get("name", "?"))[:24])
            av = str(m.get("av") or "")[:12]
            if av and not avatar_file(av).exists() and time.time() - self.av_asked.get(av, 0) > 20:
                self.av_asked[av] = time.time()
                self.node.send_to(room, pid, {"t": "avreq", "h": av})
        elif t == "acl":
            changed = [d for d in (m.get("docs") or [])[:8] if isinstance(d, dict) and self.access.accept(d)]
            if changed:
                self._send_docs(p2p.LOBBY, None, changed)      # пересказываем дальше
                self.access_changed()
        elif t == "avreq":
            h = str(m.get("h", ""))
            f = avatar_file(h)
            if h == self.my_avatar and f.exists():
                data = f.read_bytes()
                parts = [data[i:i + 700] for i in range(0, len(data), 700)][:20]
                for i, part in enumerate(parts):
                    self.node.send_to(room, pid, {"t": "av", "h": h, "i": i, "n": len(parts),
                                                  "d": base64.b64encode(part).decode()})
        elif t == "av":
            h, i, n = str(m.get("h", ""))[:12], int(m.get("i", 0)), int(m.get("n", 0))
            if not h or not 0 < n <= 20 or not 0 <= i < n:
                return
            got = self.av_parts.setdefault(h, {})
            try:
                got[i] = base64.b64decode(m.get("d", ""))
            except ValueError:
                return
            if len(got) == n:
                data = b"".join(got[k] for k in range(n))
                self.av_parts.pop(h, None)
                if hashlib.sha1(data).hexdigest()[:12] == h:
                    f = avatar_file(h)
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_bytes(data)
                    self.accessChanged.emit()          # перерисовать списки с аватарками

    def access_changed(self):
        before = getattr(self, "_could_cut", None)
        now = self.access.can_cut()
        self._could_cut = now
        apply_access(self.main, self)
        self.accessChanged.emit()
        if before is False and now and self.page is not None:
            self.page._system("Тебе открыли нарезку — вкладка «Нарезка» появилась сверху.")

    def set_cut(self, pid, cut):
        g = self.access.make_grant(pid, cut)
        self._send_docs(p2p.LOBBY, None, [g])
        self.accessChanged.emit()

    # -------------------------------------------- из сетевого потока
    def _on_audio(self, room, pid, seq, payload):
        if self.voice_code and room == self.voice_code:
            self.voice.on_audio(pid, seq, payload)

    def _on_video(self, room, pid, chunk):
        v = self.views.get(pid)
        if v is not None:
            v.feed(chunk)

    # -------------------------------------------- события сети в главном потоке
    def _on_net(self, kind, room, data):
        if kind == "msg":
            pg = pages(self.main)
            here = self.page is not None and pg.cur == "chat" and self.page.room == room \
                and self.main.isActiveWindow()
            if not here:
                self.unread += 1
                self.page_title()
                if not self.main.isActiveWindow():
                    QApplication.alert(self.main, 0)
            if self.page is not None:
                self.page.on_msg(room, data, here)
        elif kind == "peers":
            if room == self.voice_code:
                live = {x["id"] for x in data if x.get("share") and x.get("voice")}
                for pid in list(self.views):
                    if pid != self.node.pid and pid not in live:
                        self.stop_watch(pid)
            if self.page is not None:
                self.page.on_peers(room, data)
        elif kind == "status":
            if self.page is not None:
                self.page.on_status(data)
        elif kind == "watchers" and self.page is not None:
            self.page.on_watchers(data)

    def page_title(self):
        pages(self.main).set_title("chat", f"Чат ({self.unread})" if self.unread else "Чат")

    def read_all(self):
        if self.unread:
            self.unread = 0
            self.page_title()

    # -------------------------------------------- голос / экран
    def _device(self, kind):
        want = self.node.cfg.get(kind)
        devs = QMediaDevices.audioInputs() if kind == "mic" else QMediaDevices.audioOutputs()
        return next((d for d in devs if bytes(d.id()).hex() == want), None)

    def join_voice(self, room):
        if self.voice_code == room:
            return True
        self.leave_voice()
        if not self.voice.start(self._device("mic"), self._device("out")):
            return False
        self.voice_code = room
        self.node.set_voice(room)
        return True

    def leave_voice(self):
        if self.voice_code is None:
            return
        self.stop_share()
        for pid in list(self.views):
            self.stop_watch(pid)
        self.voice.stop()
        self.node.set_voice(None)
        self.voice_code = None
        if self.page is not None:
            self.page.refresh_stage()

    def start_share(self, monitor, quality):
        if self.voice_code is None:
            return
        self.node.share_label = quality.replace(" к/с", "")
        self.node.set_share(self.voice_code)
        if self.page is not None:
            self.page.refresh_stage()           # появится своя плитка стрима
            t = self.page.stage.stream_tile(self.node.pid)
            if t is not None:
                v = t.ensure_view()
                self.views[self.node.pid] = v
                v.play()
                t.set_watching(True)
                self.sender.local = v.feed     # свой стрим виден и себе
        self.sender.start(monitor, quality)
        if self.page is not None:
            self.page.stage.set_sharing(True)

    def stop_share(self):
        self.sender.local = None
        self.sender.stop()
        self.node.set_share(None)
        v = self.views.pop(self.node.pid, None)
        if v is not None:
            v.stop()
        if self.page is not None:
            self.page.stage.set_sharing(False)
            self.page.refresh_stage()

    def start_watch(self, pid):
        if self.voice_code is None or self.page is None:
            return
        t = self.page.stage.stream_tile(pid)
        if t is None:
            return
        v = t.ensure_view()
        self.views[pid] = v
        v.play()
        t.set_watching(True)
        self.node.watch(self.voice_code, pid, True)

    def stop_watch(self, pid):
        if self.voice_code:
            self.node.watch(self.voice_code, pid, False)
        v = self.views.pop(pid, None)
        if v is not None:
            v.stop()
        if self.page is not None:
            t = self.page.stage.stream_tile(pid)
            if t is not None:
                t.set_watching(False)
            if self.page.full_key == "s:" + pid:
                self.page.toggle_full(None)

    def shutdown(self):
        try:
            self.stop_share()
            self.voice.stop()
            if self.page is not None:
                self.page.stage.shutdown()
        finally:
            self.node.stop()

    def make_page(self):
        self.page = ChatPage(self)
        return self.page


# ====================================================================== страница
class ChatPage(QWidget):
    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        self.node = ctrl.node
        self.room = p2p.LOBBY
        self.peer_cache = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack)
        self.welcome = WelcomePanel(ctrl)
        self.stack.addWidget(self.welcome)
        chat_w = QWidget()
        self.stack.addWidget(chat_w)
        root = QVBoxLayout(chat_w)
        root.setContentsMargins(8, 4, 8, 8)

        # --- шапка
        top = QHBoxLayout()
        top.addWidget(_label("Чат", "title"))
        self.status = _label("Подключаюсь к сети…", "hint")
        top.addWidget(self.status, 1)
        top.addWidget(_label("Моё имя:", "muted"))
        self.name_edit = QLineEdit(self.node.name)
        self.name_edit.setMaximumWidth(180)
        self.name_edit.editingFinished.connect(lambda: self.node.set_name(self.name_edit.text()))
        top.addWidget(self.name_edit)
        self.av_btn = QToolButton()
        self.av_btn.setIconSize(QSize(28, 28))
        self.av_btn.setAutoRaise(True)
        self.av_btn.setToolTip("Сменить аватарку")
        self.av_btn.clicked.connect(self._change_avatar)
        top.addWidget(self.av_btn)
        if ctrl.access.is_owner:
            self.users_btn = QToolButton()
            self.users_btn.setText("👥 Доступ")
            self.users_btn.setToolTip("Кому открыта нарезка")
            self.users_btn.setPopupMode(QToolButton.InstantPopup)
            self.users_menu = QMenu(self.users_btn)
            self.users_menu.aboutToShow.connect(self._fill_users)
            self.users_btn.setMenu(self.users_menu)
            top.addWidget(self.users_btn)
        root.addLayout(top)

        split = QSplitter(Qt.Horizontal)
        root.addWidget(split, 1)

        # --- слева: комнаты и голос
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(_label("Комнаты", "muted"))
        self.rooms = QListWidget()
        self.rooms.currentItemChanged.connect(self._room_changed)
        lv.addWidget(self.rooms, 1)
        row = QHBoxLayout()
        b = _btn("＋ По коду", tip="Войти в комнату, код которой дал друг")
        b.clicked.connect(self._join_code)
        row.addWidget(b)
        b = _btn("✨ Новая", tip="Создать комнату со случайным кодом и скопировать код")
        b.clicked.connect(self._new_room)
        row.addWidget(b)
        lv.addLayout(row)
        row = QHBoxLayout()
        b = _btn("📋 Код", kind="ghost", tip="Скопировать код комнаты — отправь его другу")
        b.clicked.connect(self._copy_code)
        row.addWidget(b)
        self.leave_btn = _btn("Выйти", kind="ghost", tip="Выйти из этой комнаты")
        self.leave_btn.clicked.connect(self._leave_room)
        row.addWidget(self.leave_btn)
        lv.addLayout(row)

        card = QWidget()
        card.setProperty("role", "card")
        cv = QVBoxLayout(card)
        cv.addWidget(_label("🔊 Голос", "muted"))
        self.voice_list = QListWidget()
        self.voice_list.setIconSize(QSize(24, 24))
        self.voice_list.setMaximumHeight(130)
        cv.addWidget(self.voice_list)
        self.voice_btn = _btn("🎧 Войти в голос", kind="primary")
        self.voice_btn.clicked.connect(self._toggle_voice)
        cv.addWidget(self.voice_btn)
        row = QHBoxLayout()
        dev = QToolButton()
        dev.setText("⚙ Микрофон и динамики")
        dev.setPopupMode(QToolButton.InstantPopup)
        self.dev_menu = QMenu(dev)
        self.dev_menu.aboutToShow.connect(self._fill_devices)
        dev.setMenu(self.dev_menu)
        row.addWidget(dev)
        cv.addLayout(row)
        self.level = QProgressBar()
        self.level.setRange(0, 100)
        self.level.setTextVisible(False)
        self.level.setFixedHeight(5)
        cv.addWidget(self.level)
        lv.addWidget(card)
        split.addWidget(left)

        # --- центр: экран + сообщения
        center = QSplitter(Qt.Vertical)
        from .voice_stage import Stage
        self.stage = Stage()
        self.stage.hide()
        self.stage.micToggled.connect(lambda on: (self.ctrl.voice.set_muted(on), self._fill_voice()))
        self.stage.deafToggled.connect(lambda on: (self.ctrl.voice.set_deafened(on), self._fill_voice()))
        self.stage.shareRequested.connect(self.ctrl.start_share)
        self.stage.shareStop.connect(self.ctrl.stop_share)
        self.stage.leave.connect(self._leave_voice)
        self.stage.watch.connect(self.ctrl.start_watch)
        self.stage.unwatch.connect(self.ctrl.stop_watch)
        self.stage.fullRequested.connect(lambda k: self.toggle_full(None if self._full else k))
        self.stage.devices.connect(lambda: (self._fill_devices(), self.dev_menu.exec(QCursor.pos())))
        center.addWidget(self.stage)
        self.center = center

        msgs = QWidget()
        mv = QVBoxLayout(msgs)
        mv.setContentsMargins(0, 0, 0, 0)
        self.room_title = _label("", "title")
        mv.addWidget(self.room_title)
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        mv.addWidget(self.view, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("Сообщение…  (Enter — отправить)")
        self.input.setMaxLength(p2p.MAX_TEXT)
        self.input.returnPressed.connect(self._send)
        row.addWidget(self.input, 1)
        b = _btn("Отправить", kind="primary")
        b.clicked.connect(self._send)
        row.addWidget(b)
        mv.addLayout(row)
        center.addWidget(msgs)
        center.setStretchFactor(0, 3)
        center.setStretchFactor(1, 2)
        split.addWidget(center)

        # --- справа: кто в комнате
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.people_lbl = _label("В комнате", "muted")
        rv.addWidget(self.people_lbl)
        self.people = QListWidget()
        self.people.setIconSize(QSize(28, 28))
        rv.addWidget(self.people, 1)
        if ctrl.access.is_owner:
            self.cut_btn = _btn("✂ Дать нарезку", tip="Открыть выбранному человеку вкладку «Нарезка»")
            self.cut_btn.clicked.connect(self._toggle_cut)
            rv.addWidget(self.cut_btn)
            self.people.currentItemChanged.connect(lambda *_: self._update_cut_btn())
        rv.addWidget(_label("Код комнаты — как пароль: кто его знает, тот и зайдёт.\n"
                            "Голос — лучше в наушниках.", "hint"))
        split.addWidget(right)
        split.setSizes([230, 700, 200])
        self._around = [left, right, msgs, self.status, self.name_edit, self.stage.title]
        self.full_key = None
        self._full = False

        split.setStretchFactor(1, 1)

        self.ctrl.voice.levelChanged.connect(self.level.setValue)
        self.ctrl.voice.speakingChanged.connect(self._fill_voice)
        self.ctrl.voice.error.connect(lambda t: self._system(t))
        self.ctrl.sender.stopped.connect(self._share_stopped)
        self.ctrl.voice.speakingChanged.connect(self.refresh_stage)
        self._fill_rooms()
        self._update_voice_ui()
        ctrl.accessChanged.connect(self._on_access)
        self._on_access()

    # -------------------------------------------- доступ
    def _on_access(self):
        self.stack.setCurrentIndex(1 if self.ctrl.registered else 0)
        if self.ctrl.registered:
            self.name_edit.setText(self.node.name)
        self.av_btn.setIcon(avatar_icon(self.ctrl.my_avatar, self.node.pid, self.node.name))
        self.on_peers(self.room, self.node.peers(self.room))

    def _change_avatar(self):
        path = pick_avatar(self)
        if path and not self.ctrl.set_avatar(path):
            self._system("Не получилось открыть картинку.")

    def _peer(self, pid):
        return next((x for x in self.peer_cache.get(self.room, []) if x["id"] == pid), None)

    def _update_cut_btn(self):
        it = self.people.currentItem()
        p = self._peer(it.data(Qt.UserRole)) if it else None
        if not p:
            self.cut_btn.setEnabled(False)
            self.cut_btn.setText("✂ Дать нарезку")
            self.cut_btn.setToolTip("Выбери человека в списке")
            return
        has = self.ctrl.access.has_cut(p["id"])
        self.cut_btn.setEnabled(True)
        self.cut_btn.setText(f"✖ Забрать нарезку у {p['name']}" if has else f"✂ Дать нарезку: {p['name']}")

    def _toggle_cut(self):
        it = self.people.currentItem()
        p = self._peer(it.data(Qt.UserRole)) if it else None
        if p:
            self.ctrl.set_cut(p["id"], not self.ctrl.access.has_cut(p["id"]))
            self.on_peers(self.room, self.node.peers(self.room))

    def _fill_users(self):
        m = self.users_menu
        m.clear()
        a = self.ctrl.access
        m.addSection("Нарезка открыта (галочка) — все, кого видел в сети")
        users = a.data.get("users", {})
        if not users:
            m.addAction("— пока никого не было").setEnabled(False)
        for pid, u in sorted(users.items(), key=lambda kv: kv[1].get("name", "").lower()):
            act = m.addAction(f"{u.get('name', '?')}   ·  {pid[:6]}")
            act.setCheckable(True)
            act.setChecked(a.has_cut(pid))
            act.triggered.connect(lambda on, t=pid: (self.ctrl.set_cut(t, on),
                                                     self.on_peers(self.room, self.node.peers(self.room))))

    # -------------------------------------------- комнаты
    def _room_label(self, code):
        return "🌐 Все в Lumon" if code == p2p.LOBBY else f"# {code}"

    def _fill_rooms(self, select=None):
        select = select or self.room
        self.rooms.blockSignals(True)
        self.rooms.clear()
        for code in self.node.room_list():
            it = QListWidgetItem(self._room_label(code))
            it.setData(Qt.UserRole, code)
            self.rooms.addItem(it)
            if code == select:
                self.rooms.setCurrentItem(it)
        self.rooms.blockSignals(False)
        self._show_room(select)

    def _room_changed(self, cur, prev):
        if cur is not None:
            self._show_room(cur.data(Qt.UserRole))

    def _show_room(self, code):
        if self.node.room(code) is None:
            code = p2p.LOBBY
        self.room = code
        self.room_title.setText(self._room_label(code))
        self.leave_btn.setEnabled(code != p2p.LOBBY)
        r = self.node.room(code)
        self.view.clear()
        for m in (r.history[-200:] if r else []):
            self._append(m)
        self.on_peers(code, self.node.peers(code))
        for i in range(self.rooms.count()):
            it = self.rooms.item(i)
            if it.data(Qt.UserRole) == code:
                it.setText(self._room_label(code))
        self.ctrl.read_all()

    def _join_code(self):
        code, ok = QInputDialog.getText(self, "Войти в комнату", "Код комнаты (его дал друг):")
        if ok and code.strip():
            r = self.node.join(code)
            if r:
                self._fill_rooms(r.code)

    def _new_room(self):
        code = f"{random.choice(WORDS)}-{random.choice(WORDS)}-{random.randint(100, 999)}"
        r = self.node.join(code)
        self._fill_rooms(r.code)
        QGuiApplication.clipboard().setText(r.code)
        self._system(f"Комната создана. Код «{r.code}» скопирован — отправь его друзьям.")

    def _copy_code(self):
        QGuiApplication.clipboard().setText(self.room)
        self._system(f"Код «{self.room}» скопирован.")

    def _leave_room(self):
        if self.room == p2p.LOBBY:
            return
        if self.ctrl.voice_code == self.room:
            self.ctrl.leave_voice()
            self._update_voice_ui()
        self.node.leave(self.room)
        self._fill_rooms(p2p.LOBBY)

    # -------------------------------------------- сообщения
    def _append(self, m):
        t = time.strftime("%H:%M", time.localtime(m.get("ts", 0)))
        me = m.get("from") == self.node.pid
        col = C["accent_text"] if me else _color(m.get("from", ""))
        av = m.get("av") or (self.ctrl.my_avatar if me else "")
        f = avatar_file(av) if av else None
        if f is not None and f.exists():
            pic = f'<img src="{f.as_uri()}" width="22" height="22"> '
        else:
            pic = f'<span style="background:{_color(m.get("from", ""))}; color:#15181e">&nbsp;{esc((m.get("name") or "?")[:1].upper())}&nbsp;</span> '
        self.view.append(
            f'<div style="margin:2px 0">{pic}<span style="color:{C["faint"]}">{t}</span> '
            f'<b style="color:{col}">{esc(m.get("name", "?"))}</b> '
            f'<span style="color:{C["text"]}">{_linkify(esc(m.get("text", "")))}</span></div>')

    def _system(self, text):
        self.view.append(f'<div style="color:{C["muted"]}"><i>{esc(text)}</i></div>')

    def on_msg(self, room, m, here):
        if room == self.room:
            self._append(m)
        else:
            for i in range(self.rooms.count()):
                it = self.rooms.item(i)
                if it.data(Qt.UserRole) == room:
                    it.setText(self._room_label(room) + "  ●")

    def _send(self):
        text = self.input.text()
        m = self.node.send_text(self.room, text)
        if m:
            self._append(m)
            self.input.clear()
            if not self.node.peers(self.room):
                self._system("Пока в комнате никого нет — сообщение увидят те, кто зайдёт и застанет тебя в сети.")

    # -------------------------------------------- участники
    def on_peers(self, room, peers):
        self.peer_cache[room] = peers
        if room != self.room:
            if room == self.ctrl.voice_code:
                self._fill_voice()
            return
        self.people.clear()
        self.people_lbl.setText(f"В комнате · {len(peers) + 1}")
        me = QListWidgetItem(avatar_icon(self.ctrl.my_avatar, self.node.pid, self.node.name),
                             f"{self.node.name} (я)")
        me.setForeground(QColor(C["accent_text"]))
        self.people.addItem(me)
        for p in sorted(peers, key=lambda x: x["name"].lower()):
            icons = (" 🎙" if p.get("voice") else "") + (" 🖥" if p.get("share") else "")
            if p.get("own"):
                icons = " 👑" + icons
            elif self.ctrl.access.is_owner and self.ctrl.access.has_cut(p["id"]):
                icons = " ✂" + icons
            it = QListWidgetItem(avatar_icon(p.get("av"), p["id"], p["name"]), f"{p['name']}{icons}")
            it.setForeground(QColor(_color(p["id"])))
            it.setData(Qt.UserRole, p["id"])
            it.setToolTip("Показывает экран — двойной щелчок, чтобы смотреть" if p.get("share")
                          else f"{p['addr'][0]}:{p['addr'][1]}")
            self.people.addItem(it)
        self._fill_voice()
        self.refresh_stage()
        if hasattr(self, "cut_btn"):
            self._update_cut_btn()

    def _fill_voice(self):
        self.voice_list.clear()
        vc = self.ctrl.voice_code
        if vc is None:
            self.voice_list.addItem("— никого, ты не в голосе")
            return
        speaking = self.ctrl.voice.speaking()
        mine = self.ctrl.voice.me_speaking
        it = QListWidgetItem(avatar_icon(self.ctrl.my_avatar, self.node.pid, self.node.name),
                             ("🔊 " if mine else "") + self.node.name +
                             (" 🔇" if self.ctrl.voice.muted or self.ctrl.voice.deafened else ""))
        it.setForeground(QColor(C["success"] if mine else C["text"]))
        self.voice_list.addItem(it)
        for p in self.peer_cache.get(vc, []):
            if not p.get("voice"):
                continue
            on = p["id"] in speaking
            it = QListWidgetItem(avatar_icon(p.get("av"), p["id"], p["name"]),
                                 ("🔊 " if on else "") + p["name"] + (" 🔇" if p.get("muted") else ""))
            it.setForeground(QColor(C["success"] if on else C["text2"]))
            self.voice_list.addItem(it)

    def on_status(self, st):
        n = st["rooms"].get(self.room, 0)
        dht = st["dht"]
        net = f"сеть: {dht} узлов" if dht >= 8 else "ищу сеть… (если долго — разреши Lumon доступ в брандмауэре)"
        self.status.setText(f"{net} · в этой комнате онлайн: {n} · порт {st['port']}")

    def on_watchers(self, n):
        self.stage.share.setToolTip(f"Остановить показ экрана · смотрят: {n}")

    def _toggle_voice(self):
        if self.ctrl.voice_code == self.room:
            self._leave_voice()
            return
        if self.ctrl.join_voice(self.room):
            self._system("Ты в голосе. Лучше в наушниках, иначе друзья услышат себя.")
        self._update_voice_ui()

    def _leave_voice(self):
        self.ctrl.leave_voice()
        self.stage.mic.setChecked(False)
        self.stage.deaf.setChecked(False)
        self._update_voice_ui()

    def _update_voice_ui(self):
        inside = self.ctrl.voice_code is not None
        here = self.ctrl.voice_code == self.room
        self.voice_btn.setText("📴 Выйти из голоса" if here else
                               ("🎧 Перейти в голос этой комнаты" if inside else "🎧 Войти в голос"))
        theme.mark(self.voice_btn, kind="ghost" if here else "primary")
        self.refresh_stage()
        self._fill_voice()

    def refresh_stage(self):
        """Плитки голосового экрана: участники голоса и их стримы."""
        vc = self.ctrl.voice_code
        show = vc is not None and vc == self.room
        if show and not self.stage.isVisible():
            self.stage.setVisible(True)
            h = max(400, self.center.height())
            self.center.setSizes([int(h * 0.72), int(h * 0.28)])   # голосовой экран — главный
        elif not show:
            self.stage.setVisible(False)
            return
        r = self.node.room(vc)
        self.stage.title.setText("🔊 " + self._room_label(vc).lstrip("#🌐 "))
        speaking = self.ctrl.voice.speaking()
        me_pid = self.node.pid
        items, streams = [], []
        av = self.ctrl.my_avatar
        items.append({"key": "u:" + me_pid, "kind": "user", "name": self.node.name,
                      "pixmap": lambda side, a=av, n=self.node.name: avatar_pixmap(a, me_pid, n, side),
                      "avatar": avatar_file(av) if av else None, "color": _color(me_pid),
                      "muted": self.ctrl.voice.muted or self.ctrl.voice.deafened,
                      "speaking": self.ctrl.voice.me_speaking})
        if self.node.share_room == (r.tag if r else None):
            streams.append({"key": "s:" + me_pid, "kind": "stream", "name": self.node.name + " (ты)",
                            "quality": self.node.share_label, "own": True})
        for p in sorted(self.peer_cache.get(vc, []), key=lambda x: x["name"].lower()):
            if not p.get("voice"):
                continue
            pa = p.get("av") or ""
            items.append({"key": "u:" + p["id"], "kind": "user", "name": p["name"],
                          "pixmap": lambda side, a=pa, i=p["id"], n=p["name"]: avatar_pixmap(a, i, n, side),
                          "avatar": avatar_file(pa) if pa and avatar_file(pa).exists() else None,
                          "color": _color(p["id"]), "muted": p.get("muted"), "speaking": p["id"] in speaking})
            if p.get("share"):
                streams.append({"key": "s:" + p["id"], "kind": "stream", "name": p["name"],
                                "quality": p.get("sq", "")})
        self.stage.sync(streams + items)

    def toggle_full(self, key):
        """Стрим во весь монитор: прячем всё вокруг и разворачиваем окно (mpv не трогаем)."""
        main = self.ctrl.main
        on = key is not None and not self._full
        self._full = on
        self.full_key = key if on else None
        for w in self._around:
            w.setVisible(not on)
        bar = getattr(pages(main), "bar", None)
        if bar is not None:
            bar.setVisible(not on)
        for i in range(self.stage.layout().count()):
            it = self.stage.layout().itemAt(i)
            if it.layout() is not None:          # нижняя панель
                for j in range(it.layout().count()):
                    w = it.layout().itemAt(j).widget()
                    if w is not None:
                        w.setVisible(not on)
        if self.stage.focus != self.full_key:
            self.stage.toggle_focus(self.full_key or self.stage.focus)
        if on:
            self._was_max = main.isMaximized()
            main.showFullScreen()
        elif getattr(self, "_was_max", False):
            main.showMaximized()
        else:
            main.showNormal()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape and self._full:
            self.toggle_full(None)
            return
        super().keyPressEvent(e)

    def _share_stopped(self, reason):
        self.ctrl.stop_share()
        if reason:
            self._system(reason)

    def _fill_devices(self):
        m = self.dev_menu
        m.clear()
        for kind, title, devs, default in (
                ("mic", "Микрофон", QMediaDevices.audioInputs(), QMediaDevices.defaultAudioInput()),
                ("out", "Динамики / наушники", QMediaDevices.audioOutputs(), QMediaDevices.defaultAudioOutput())):
            m.addSection(title)
            cur = self.node.cfg.get(kind)
            a = m.addAction(f"По умолчанию ({default.description()})")
            a.setCheckable(True)
            a.setChecked(not cur)
            a.triggered.connect(lambda *_, k=kind: self._set_device(k, None))
            for d in devs:
                did = bytes(d.id()).hex()
                a = m.addAction(d.description())
                a.setCheckable(True)
                a.setChecked(cur == did)
                a.triggered.connect(lambda *_, k=kind, i=did: self._set_device(k, i))

    def _set_device(self, kind, did):
        if did:
            self.node.cfg[kind] = did
        else:
            self.node.cfg.pop(kind, None)
        self.node.save_cfg()
        code = self.ctrl.voice_code
        if code:                               # переоткрываем звук на новом устройстве
            self.ctrl.voice.stop()
            self.ctrl.voice.start(self.ctrl._device("mic"), self.ctrl._device("out"))

    # -------------------------------------------- экран
    def showEvent(self, e):
        super().showEvent(e)
        self.ctrl.read_all()
        self.input.setFocus()


def _linkify(s):
    out = []
    for w in s.split(" "):
        if w.startswith(("http://", "https://")):
            w = f'<a style="color:{C["accent_text"]}" href="{w}">{w}</a>'
        out.append(w)
    return " ".join(out)


def setup(main):
    """Создать узел чата и вкладку «Чат» (F12). Ошибка здесь не мешает нарезке."""
    ctrl = ChatController(main)
    main._chat = ctrl
    pg = pages(main)
    pg.add("chat", "Чат", ctrl.make_page, order=90,
           tip="Чат, голос и демонстрация экрана с другими пользователями Lumon (F12)")
    act = QAction("Чат", main)
    act.setShortcut("F12")
    act.triggered.connect(lambda *_: pg.show("chat"))
    main.addAction(act)
    ctrl._could_cut = ctrl.access.can_cut()
    apply_access(main, ctrl)
    return ctrl


def apply_access(main, ctrl):
    """Без входа и разрешения — только вкладка «Чат»: нарезка и меню «Файл» спрятаны."""
    can = ctrl.access.can_cut()
    pg = pages(main)
    pg.lock("main", not can)
    pg.lock("interp", not can)                 # «Плавность» — тоже для своих
    pg.main_action.setEnabled(can)
    for a in main.menuBar().actions():
        if a.text() == "Файл":
            a.setVisible(can)
        elif a.menu() is not None:
            for sub in a.menu().actions():      # «Горячие клавиши» — про нарезку
                if sub.text() == "Горячие клавиши":
                    sub.setVisible(can)
    main.setAcceptDrops(can)                    # перетаскивание видео в окно
    if not can:
        try:
            if not main.video.is_paused():
                main.video.pause()
        except Exception:
            pass
        pg.show("chat")


class WelcomePanel(QWidget):
    """Первый запуск: придумать ник и поставить аватарку."""

    def __init__(self, ctrl):
        super().__init__()
        self.ctrl = ctrl
        self.avatar_path = None
        v = QVBoxLayout(self)
        v.addStretch(1)
        box = QWidget()
        box.setProperty("role", "card")
        box.setMaximumWidth(480)
        b = QVBoxLayout(box)
        b.setContentsMargins(28, 24, 28, 24)
        b.setSpacing(12)
        b.addWidget(_label("Добро пожаловать в Lumon", "title"))
        hint = _label("Придумай ник и поставь аватарку — так тебя увидят в чате и в голосе.", "muted")
        hint.setWordWrap(True)
        b.addWidget(hint)
        row = QHBoxLayout()
        self.av = QToolButton()
        self.av.setIconSize(QSize(72, 72))
        self.av.setAutoRaise(True)
        self.av.setToolTip("Выбрать аватарку")
        self.av.clicked.connect(self._pick)
        row.addWidget(self.av)
        col = QVBoxLayout()
        self.nick = QLineEdit()
        self.nick.setPlaceholderText("Твой ник")
        self.nick.setMaxLength(24)
        self.nick.textChanged.connect(self._preview)
        self.nick.returnPressed.connect(self._go)
        col.addWidget(self.nick)
        pick = _btn("🖼 Выбрать аватарку", kind="ghost")
        pick.clicked.connect(self._pick)
        col.addWidget(pick)
        row.addLayout(col, 1)
        b.addLayout(row)
        self.go = _btn("Войти", kind="primary")
        self.go.setMinimumHeight(38)
        self.go.clicked.connect(self._go)
        b.addWidget(self.go)
        h = QHBoxLayout()
        h.addStretch(1)
        h.addWidget(box, 2)
        h.addStretch(1)
        v.addLayout(h)
        v.addStretch(2)
        name = ctrl.node.name
        if name and name != "Гость":
            self.nick.setText(name)
        self._preview()

    def _preview(self):
        name = self.nick.text().strip() or "?"
        if self.avatar_path:
            pm = QPixmap(self.avatar_path)
            side = min(pm.width(), pm.height())
            pm = pm.copy((pm.width() - side) // 2, (pm.height() - side) // 2, side, side)
            out = QPixmap(144, 144)
            out.fill(Qt.transparent)
            p = QPainter(out)
            p.setRenderHint(QPainter.Antialiasing)
            path = QPainterPath()
            path.addEllipse(0, 0, 144, 144)
            p.setClipPath(path)
            p.drawPixmap(out.rect(), pm)
            p.end()
            out.setDevicePixelRatio(2)
            self.av.setIcon(QIcon(out))
        else:
            self.av.setIcon(QIcon(avatar_pixmap("", self.ctrl.node.pid, name, 72)))
        self.go.setEnabled(bool(self.nick.text().strip()))

    def _pick(self):
        path = pick_avatar(self)
        if path and not QPixmap(path).isNull():
            self.avatar_path = path
            self._preview()

    def _go(self):
        name = self.nick.text().strip()
        if name:
            self.ctrl.register(name, self.avatar_path)

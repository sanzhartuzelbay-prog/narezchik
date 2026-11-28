"""
ГЛАВНОЕ ОКНО: плеер, таймлайн в стиле After Effects и вкладки:
  «Отрезок»          — нарезка одного куска (I / O → Сохранить)
  «Отбор планов»     — отметки кадров и поиск склеек (как скрипт ScenePack)
  «Сценпак и экспорт» — собранные планы, просмотр, экспорт файлами «Имя 1, Имя 2…»
"""
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QComboBox, QFileDialog, QInputDialog,
                               QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
                               QProgressBar, QPushButton, QRadioButton, QSlider, QSpinBox,
                               QSplitter, QTabWidget, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from . import config, updater
from .cut_engine import FAST, REENCODE, SMART, CutJob, cut
from .ffmpeg_tools import (CANCEL, FROZEN, Cancelled, MediaInfo, ToolError, format_time,
                           parse_time, probe)
from .hotkeys import HotkeyFilter
from .player import VideoPlayer
from .scenepack import INVALID_NAME, Project, Shot, build_shots, next_file_number
from .timeline import AETimeline, timecode

VIDEO_FILTER = ("Видео (*.mkv *.mp4 *.m4v *.mov *.avi *.ts *.m2ts *.mts *.wmv *.flv "
                "*.webm *.mpg *.mpeg *.vob *.3gp);;Все файлы (*)")

MODE_INFO = {
    SMART: ("Точно (рекомендуется)",
            "Точно до кадра. Перекодируются только края (до ключевых кадров),\n"
            "основная часть копируется без изменений. Обычно занимает секунды."),
    FAST: ("Быстро (по ключевому кадру)",
           "Мгновенно и 100% без потерь, но начало сдвигается назад\n"
           "к ближайшему ключевому кадру (может захватить несколько секунд)."),
    REENCODE: ("Перекодировать целиком",
               "Весь отрезок перекодируется. Медленнее. Используйте, если\n"
               "в «точном» режиме файл получился с артефактами."),
}
FORMATS = [("auto", "Как исходник (MP4 или MKV)"), ("mp4", "MP4"), ("mkv", "MKV")]


# ------------------------------------------------------------------
#  Фоновая задача (нарезка, поиск склеек, экспорт), чтобы окно не зависало
# ------------------------------------------------------------------

class TaskWorker(QObject):
    progress = Signal(float)
    status = Signal(str)
    finished = Signal(object)
    failed = Signal(str, str)      # сообщение, подробности

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.finished.emit(self.fn(self.progress.emit, self.status.emit))
        except Cancelled:
            self.failed.emit("Отменено", "")
        except ToolError as e:
            self.failed.emit(str(e), e.details)
        except Exception as e:  # noqa
            self.failed.emit(f"Неожиданная ошибка: {e}", traceback.format_exc())


class UpdateWorker(QObject):
    """Проверка/установка обновления в фоне."""
    found = Signal(object)        # Release или None
    installed = Signal()
    failed = Signal(str)
    progress = Signal(float)

    def __init__(self, release=None):
        super().__init__()
        self.release = release

    def check(self):
        try:
            self.found.emit(updater.check_for_update())
        except Exception as e:  # noqa
            self.failed.emit(str(e))

    def install(self):
        try:
            updater.apply_update(self.release, on_progress=self.progress.emit)
            self.installed.emit()
        except Exception as e:  # noqa
            self.failed.emit(str(e))


def _btn(text, slot, tip=""):
    b = QPushButton(text)
    b.setFocusPolicy(Qt.NoFocus)
    b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    return b


class MainWindow(QMainWindow):
    def __init__(self, embed_video=True):
        super().__init__()
        self.version = updater.current_version()
        self.setWindowTitle(f"Нарезчик {self.version}")
        self.resize(1320, 900)
        self.setAcceptDrops(True)
        self.settings = QSettings()

        self.info: MediaInfo | None = None
        self.project = Project()
        # Все времена ниже — секунды от начала файла в шкале движка нарезки.
        # В отрезок входят кадры, видимые в моменты in_t и out_t (оба включительно).
        self.in_t = None
        self.out_t = None
        self.preview_until = None    # где остановить просмотр
        self.preview_queue = []      # следующие куски для «просмотра сценпака»
        self.preview_pending = None  # (начало, конец) — ждём, пока плеер перейдёт
        self.offset = 0.0            # время движка = время плеера + offset
        self._step_base = None       # куда идём при удержании ← / →
        self.task_thread = None
        self.task_worker = None
        self.upd_thread = None
        self.last_result = None

        # --- плеер ---
        self.video = VideoPlayer(embed=embed_video)
        self.video.setFocusPolicy(Qt.ClickFocus)   # клик по видео возвращает горячие клавиши
        self.video.positionChanged.connect(self._on_position)
        self.video.durationChanged.connect(self._on_duration)
        self.video.pausedChanged.connect(self._on_paused)
        self.video.fileLoaded.connect(self._on_loaded)
        # колесо над видео — по кадрам; щелчок по видео — убрать фокус из полей ввода
        self.video.wheelStep.connect(lambda d: self.step_frames(d * config.WHEEL_FRAMES))
        self.video.clicked.connect(self.video.setFocus)

        # история для Ctrl+Z / Ctrl+Shift+Z: [(что сделали, состояние ДО)]
        self.undo_stack = []
        self.redo_stack = []
        self._range_before = None    # состояние до начала перетаскивания [ ]

        self._build_ui()
        self._build_menu()
        self._bind_hotkeys()
        self._restore_settings()
        # поля ввода получают фокус только по щелчку — иначе при запуске фокус
        # оказывается в поле «Начало» и буквы-клавиши печатаются туда
        for edit in self.findChildren(QLineEdit):
            edit.setFocusPolicy(Qt.ClickFocus)
            edit.returnPressed.connect(self.video.setFocus)
        self.video.setFocus()

        self._started = time.monotonic()
        updater.cleanup_old()        # хвосты прошлого обновления
        # старый процесс мог ещё не закрыться — добрать хвосты чуть позже
        QTimer.singleShot(8000, updater.cleanup_old)
        last_ver = self.settings.value("last_version", "") or ""
        if last_ver and last_ver != self.version and updater.is_newer(self.version, last_ver):
            self.status.setText(f"✅ Нарезчик обновлён до версии {self.version}.")
        self.settings.setValue("last_version", self.version)
        if config.UPDATE_REPO and config.CHECK_UPDATES_ON_START:
            self.check_updates(silent=True)
            # если программу не закрывают днями — проверять и дальше
            self._upd_timer = QTimer(self)
            self._upd_timer.setInterval(6 * 3600 * 1000)
            self._upd_timer.timeout.connect(self._periodic_update_check)
            self._upd_timer.start()

    # ==================================================================
    #  Интерфейс
    # ==================================================================

    def _build_ui(self):
        # ---------- таймлайн ----------
        self.timeline = AETimeline()
        self.timeline.seekRequested.connect(self._timeline_seek)
        self.timeline.rangeChanged.connect(self._on_timeline_range)
        self.timeline.rangeEditStarted.connect(self._range_drag_started)
        self.timeline.rangeEditFinished.connect(self._range_drag_finished)
        self.timeline.markClicked.connect(self.go_to_mark)
        self.timeline.markDeleteRequested.connect(self.delete_mark)
        self.timeline.shotClicked.connect(self._select_shot)
        self.timeline.shotDoubleClicked.connect(self.preview_shot)
        self.timeline.shotDeleteRequested.connect(self.delete_shot)
        self.timeline.shotTrimStarted.connect(self._shot_trim_started)
        self.timeline.shotTrimmed.connect(self._shot_trimmed)

        # ---------- кнопки под видео ----------
        self.play_btn = _btn("▶", self.toggle_play, "Пробел")
        self.play_btn.setFixedWidth(48)
        controls = QHBoxLayout()
        controls.addWidget(_btn("⏮", lambda: self.seek(0), "В начало (Home)"))
        controls.addWidget(_btn("⏪ 5с", lambda: self.step_seconds(-config.JUMP_SECONDS),
                                "Shift+←"))
        controls.addWidget(_btn("◀ кадр", lambda: self.step_frames(-1), "← или Page Up"))
        controls.addWidget(self.play_btn)
        controls.addWidget(_btn("кадр ▶", lambda: self.step_frames(1), "→ или Page Down"))
        controls.addWidget(_btn("5с ⏩", lambda: self.step_seconds(config.JUMP_SECONDS),
                                "Shift+→"))
        controls.addSpacing(12)
        controls.addWidget(_btn("[ Начало (Q)", self.set_in, "Начало отрезка = кадр на экране (Q, I или B)"))
        controls.addWidget(_btn("Конец (E) ]", self.set_out, "Конец отрезка = кадр на экране, входит (E, O или N)"))
        controls.addWidget(_btn("◆ Отметить (W)", self.add_mark, "Отметить кадр для сценпака (W, M или *)"))
        controls.addStretch()
        controls.addWidget(QLabel("Масштаб:"))
        controls.addWidget(_btn("−", self.timeline.zoom_out, "Отдалить (−, Alt+колесо)"))
        controls.addWidget(_btn("+", self.timeline.zoom_in, "Приблизить (=, Alt+колесо)"))
        controls.addWidget(_btn("⇔", self.timeline.zoom_fit, "Весь фильм (;)"))
        controls.addSpacing(12)
        controls.addWidget(QLabel("🔊"))
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setFixedWidth(90)
        self.volume.setFocusPolicy(Qt.NoFocus)
        self.volume.valueChanged.connect(self.video.set_volume)
        controls.addWidget(self.volume)

        player_box = QWidget()
        pl = QVBoxLayout(player_box)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addWidget(self.video, 1)
        pl.addLayout(controls)
        pl.addWidget(self.timeline)

        # ---------- вкладки ----------
        self.tabs = QTabWidget()
        self.tabs.setFocusPolicy(Qt.NoFocus)
        self.tabs.addTab(self._build_range_tab(), "Отрезок")
        self.tabs.addTab(self._build_marks_tab(), "Отбор планов")
        self.tabs.addTab(self._build_pack_tab(), "Сценпак и экспорт")

        bottom = QWidget()
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        # выбор сценпака (персонажа) — у каждого свои отметки, планы и имя файлов
        packs_row = QHBoxLayout()
        packs_row.addWidget(QLabel("Сценпак:"))
        self.pack_box = QComboBox()
        self.pack_box.setFocusPolicy(Qt.NoFocus)
        self.pack_box.setMinimumWidth(160)
        self.pack_box.setToolTip("Например, по персонажам: у каждого сценпака свои отметки, "
                                 "планы и имя файлов")
        self.pack_box.currentIndexChanged.connect(self._pack_switch)
        packs_row.addWidget(self.pack_box, 1)
        packs_row.addWidget(_btn("+ Новый", self.new_pack,
                                 "Новый пустой сценпак — например, для другого персонажа"))
        packs_row.addWidget(_btn("✎", self.rename_pack, "Переименовать сценпак"))
        packs_row.addWidget(_btn("🗑", self.delete_pack, "Удалить сценпак"))
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.addLayout(packs_row)
        left.addWidget(self.tabs, 1)
        bl.addLayout(left, 5)
        bl.addWidget(self._build_tracks_box(), 3)
        bl.addWidget(self._build_save_box(), 3)
        bottom.setMaximumHeight(340)

        split = QSplitter(Qt.Vertical)
        split.addWidget(player_box)
        split.addWidget(bottom)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        split.setChildrenCollapsible(False)

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.addWidget(self._build_update_banner())
        lay.addWidget(split)
        self.setCentralWidget(central)

    def _build_update_banner(self):
        """Полоска сверху: «Скачиваю обновление…» → «Версия X готова [Перезапустить]»."""
        self.upd_banner = QFrame()
        self.upd_banner.setStyleSheet(
            "QFrame { background: #24406e; border-radius: 6px; }"
            "QLabel { color: #e8f0ff; } QPushButton { padding: 4px 12px; }")
        row = QHBoxLayout(self.upd_banner)
        row.setContentsMargins(10, 6, 10, 6)
        self.upd_label = QLabel("")
        self.upd_label.setWordWrap(True)
        row.addWidget(self.upd_label, 1)
        self.upd_restart_btn = _btn("⟳  Перезапустить и обновить", self._upd_restart_now,
                                    "Установить обновление сейчас (несколько секунд)")
        self.upd_later_btn = _btn("При закрытии", self._upd_later,
                                  "Обновление установится, когда вы закроете программу")
        row.addWidget(self.upd_restart_btn)
        row.addWidget(self.upd_later_btn)
        self.upd_banner.hide()
        return self.upd_banner

    def _build_range_tab(self):
        w = QWidget()
        g = QGridLayout(w)
        self.in_edit = QLineEdit()
        self.out_edit = QLineEdit()
        for e in (self.in_edit, self.out_edit):
            e.setPlaceholderText("чч:мм:сс.мс")
            e.setStyleSheet("font-family: Consolas, monospace;")
        self.in_edit.editingFinished.connect(lambda: self._edit_time(self.in_edit, "in"))
        self.out_edit.editingFinished.connect(lambda: self._edit_time(self.out_edit, "out"))
        self.dur_label = QLabel("—")
        g.addWidget(QLabel("Начало:"), 0, 0)
        g.addWidget(self.in_edit, 0, 1)
        g.addWidget(_btn("→", lambda: self.go_range("in"), "Перейти к началу (Shift+Q)"), 0, 2)
        g.addWidget(QLabel("Конец:"), 1, 0)
        g.addWidget(self.out_edit, 1, 1)
        g.addWidget(_btn("→", lambda: self.go_range("out"), "Перейти к концу (Shift+E)"), 1, 2)
        g.addWidget(QLabel("Длина:"), 2, 0)
        g.addWidget(self.dur_label, 2, 1)
        row = QHBoxLayout()
        row.addWidget(_btn("▷ Просмотр (P)", self.preview_range, "Проиграть отрезок"))
        row.addWidget(_btn("Сбросить", self.clear_range, "Убрать начало и конец"))
        g.addLayout(row, 3, 0, 1, 3)
        self.add_range_btn = QPushButton("➕  В сценпак  (R)")
        self.add_range_btn.setFocusPolicy(Qt.NoFocus)
        self.add_range_btn.setMinimumHeight(38)
        self.add_range_btn.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.add_range_btn.setToolTip("Добавить отрезок [ ] в сценпак — как план из отмеченных "
                                      "кадров. Потом все сохраняются вместе кнопкой «Экспорт».")
        self.add_range_btn.clicked.connect(self.add_range_to_pack)
        self.save_btn = QPushButton("💾  Сохранить один  (Ctrl+S)")
        self.save_btn.setFocusPolicy(Qt.NoFocus)
        self.save_btn.setMinimumHeight(38)
        self.save_btn.setToolTip("Сохранить только этот отрезок отдельным файлом")
        self.save_btn.clicked.connect(self.save_range)
        brow = QHBoxLayout()
        brow.addWidget(self.add_range_btn, 3)
        brow.addWidget(self.save_btn, 2)
        g.addLayout(brow, 4, 0, 1, 3)
        hint = QLabel("Q — начало, E — конец, R — в сценпак. Так можно набрать несколько отрезков "
                      "и сохранить все вместе во вкладке «Сценпак и экспорт». Скобки [ ] можно "
                      "тянуть мышью.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        g.addWidget(hint, 5, 0, 1, 3)
        g.setRowStretch(6, 1)
        return w

    def _build_marks_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        row = QHBoxLayout()
        b = _btn("◆ Отметить кадр  (W)", self.add_mark, "Отметить кадр на экране (W, M или *)")
        b.setMinimumHeight(30)
        row.addWidget(b, 1)
        row.addWidget(_btn("Удалить", self.delete_selected_mark, "Удалить выбранную отметку"))
        row.addWidget(_btn("Очистить", self.clear_marks, "Удалить все отметки"))
        v.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Поиск, сек."))
        self.search_limit = QSpinBox()
        self.search_limit.setRange(1, 600)
        self.search_limit.setValue(30)
        self.search_limit.setToolTip("Максимум секунд поиска склеек с каждой стороны отметки")
        row.addWidget(self.search_limit)
        self.build_btn = _btn("Собрать планы", self.build_pack,
                              "Найти склейки вокруг отметок и добавить планы в конец сценпака")
        self.build_btn.setMinimumHeight(30)
        self.build_btn.setStyleSheet("font-weight: bold;")
        row.addWidget(self.build_btn, 1)
        v.addLayout(row)

        self.marks_tree = QTreeWidget()
        self.marks_tree.setHeaderLabels(["№", "Кадр", "Таймкод"])
        self.marks_tree.setRootIsDecorated(False)
        self.marks_tree.setFocusPolicy(Qt.NoFocus)
        self.marks_tree.setColumnWidth(0, 44)
        self.marks_tree.setColumnWidth(1, 80)
        self.marks_tree.setToolTip("Двойной щелчок переносит курсор к отмеченному кадру")
        self.marks_tree.itemDoubleClicked.connect(
            lambda it, _c: self.go_to_mark(self.marks_tree.indexOfTopLevelItem(it)))
        v.addWidget(self.marks_tree, 1)
        return w

    def _build_pack_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.pack_tree = QTreeWidget()
        self.pack_tree.setHeaderLabels(["План", "Начало", "Конец", "Длина"])
        self.pack_tree.setRootIsDecorated(False)
        self.pack_tree.setFocusPolicy(Qt.NoFocus)
        self.pack_tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.pack_tree.setToolTip("Двойной щелчок — просмотреть план")
        self.pack_tree.itemSelectionChanged.connect(self._pack_selection_changed)
        self.pack_tree.itemDoubleClicked.connect(
            lambda it, _c: self.preview_shot(self.pack_tree.indexOfTopLevelItem(it)))
        v.addWidget(self.pack_tree, 1)

        row = QHBoxLayout()
        row.addWidget(_btn("▷ План", lambda: self.preview_shot(self._selected_shot()),
                           "Просмотреть выбранный план"))
        row.addWidget(_btn("▶ Весь сценпак", self.preview_pack, "Проиграть все планы подряд"))
        row.addWidget(_btn("Удалить план", lambda: self.delete_shot(self._selected_shot())))
        row.addWidget(_btn("Очистить", self.clear_pack, "Удалить все планы"))
        v.addLayout(row)

        g = QGridLayout()
        g.addWidget(QLabel("Имя файлов:"), 0, 0)
        self.export_name = QLineEdit()
        self.export_name.setPlaceholderText("Например, Тор → Тор 1.mp4, Тор 2.mp4…")
        self.export_name.editingFinished.connect(self._save_export_settings)
        g.addWidget(self.export_name, 0, 1, 1, 2)
        g.addWidget(QLabel("Папка:"), 1, 0)
        self.export_dir = QLineEdit()
        self.export_dir.setPlaceholderText("Папка не выбрана")
        self.export_dir.editingFinished.connect(self._save_export_settings)
        g.addWidget(self.export_dir, 1, 1)
        g.addWidget(_btn("…", self.choose_export_dir), 1, 2)
        v.addLayout(g)
        self.export_btn = QPushButton("💾  Экспортировать все планы")
        self.export_btn.setFocusPolicy(Qt.NoFocus)
        self.export_btn.setMinimumHeight(36)
        self.export_btn.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.export_btn.clicked.connect(self.export_pack)
        v.addWidget(self.export_btn)
        return w

    def _build_tracks_box(self):
        tracks = QGroupBox("Дорожки в результат")
        t = QVBoxLayout(tracks)
        self.video_label = QLabel("Откройте файл (Ctrl+O) или перетащите его в окно")
        self.video_label.setWordWrap(True)
        t.addWidget(self.video_label)
        t.addWidget(QLabel("Звук:"))
        self.audio_list = QListWidget()
        self.audio_list.setMaximumHeight(90)
        self.audio_list.setFocusPolicy(Qt.NoFocus)
        t.addWidget(self.audio_list)
        t.addWidget(QLabel("Субтитры:"))
        self.subs_list = QListWidget()
        self.subs_list.setMaximumHeight(70)
        self.subs_list.setFocusPolicy(Qt.NoFocus)
        t.addWidget(self.subs_list)
        row = QHBoxLayout()
        row.addWidget(QLabel("Слушать:"))
        self.preview_track = QComboBox()
        self.preview_track.setFocusPolicy(Qt.NoFocus)
        self.preview_track.currentIndexChanged.connect(self._preview_track_changed)
        row.addWidget(self.preview_track, 1)
        t.addLayout(row)
        t.addStretch()
        return tracks

    def _build_save_box(self):
        save = QGroupBox("Сохранение")
        s = QVBoxLayout(save)
        self.mode_group = QButtonGroup(self)
        for mode in (SMART, FAST, REENCODE):
            title, tip = MODE_INFO[mode]
            rb = QRadioButton(title)
            rb.setToolTip(tip)
            rb.setFocusPolicy(Qt.NoFocus)
            rb.setProperty("mode", mode)
            self.mode_group.addButton(rb)
            s.addWidget(rb)
        row = QHBoxLayout()
        row.addWidget(QLabel("Формат:"))
        self.format_box = QComboBox()
        self.format_box.setFocusPolicy(Qt.NoFocus)
        for key, label in FORMATS:
            self.format_box.addItem(label, key)
        row.addWidget(self.format_box, 1)
        s.addLayout(row)
        row = QHBoxLayout()
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Папка для отрезков (по умолч. — рядом с фильмом)")
        row.addWidget(self.folder_edit, 1)
        row.addWidget(_btn("…", self.choose_folder, "Папка для вкладки «Отрезок»"))
        s.addLayout(row)
        prow = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(8)
        prow.addWidget(self.progress, 1)
        self.cancel_btn = _btn("Отмена", self.cancel_task, "Прервать сохранение / поиск склеек")
        self.cancel_btn.hide()
        prow.addWidget(self.cancel_btn)
        s.addLayout(prow)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.status.setOpenExternalLinks(False)
        self.status.linkActivated.connect(self._open_link)
        s.addWidget(self.status)
        s.addStretch()
        return save

    def _build_menu(self):
        m = self.menuBar().addMenu("Файл")
        m.addAction("Открыть…  (Ctrl+O)", self.choose_file)
        m.addSeparator()
        m.addAction("Выход", self.close)
        h = self.menuBar().addMenu("Справка")
        h.addAction("Горячие клавиши", self._show_hotkeys)
        h.addAction("Проверить обновления", lambda: self.check_updates(silent=False))
        self.auto_upd_action = h.addAction("Обновлять автоматически")
        self.auto_upd_action.setCheckable(True)
        self.auto_upd_action.setChecked(self.auto_update())
        self.auto_upd_action.setToolTip("Обновление скачивается в фоне и ставится при закрытии "
                                        "программы — без вопросов")
        self.auto_upd_action.toggled.connect(
            lambda on: self.settings.setValue("auto_update", bool(on)))
        h.addAction("О программе", lambda: QMessageBox.information(
            self, "О программе",
            f"Нарезчик {self.version}\n\nНарезка видео без потери качества.\n"
            "Использует ffmpeg и mpv."))

    def _show_hotkeys(self):
        QMessageBox.information(self, "Горячие клавиши", (
            "Пробел — пуск/пауза\n"
            "← / → или Page Up / Page Down — на 1 кадр\n"
            "Shift + ← / → — на 5 секунд,  ↓ / ↑ — на 60 секунд\n"
            "Home / End — в начало / конец\n\n"
            "Колесо мыши над видео — по кадрам (вниз — вперёд)\n\n"
            "Q (или I, B) — начало отрезка [,  E (или O, N) — конец отрезка ]\n"
            "R — добавить отрезок в сценпак (потом все сохраняются вместе)\n"
            "Скобки [ ] на дорожке фильма можно тянуть мышью\n"
            "Shift+Q / Shift+E — перейти к началу / концу отрезка\n"
            "P — проиграть отрезок,  Ctrl+S — сохранить отрезок\n\n"
            "W (или M, *) — отметить кадр для сценпака\n"
            "Ctrl+Z — отменить,  Ctrl+Shift+Z — вернуть\n"
            "= / − — масштаб таймлайна,  ; — весь фильм\n"
            "Alt + колесо на таймлайне — масштаб, колесо — прокрутка\n\n"
            "Клавиши работают на любой раскладке (русской, казахской, английской)."))

    def _bind_hotkeys(self):
        actions = {
            "open": self.choose_file,
            "play_pause": self.toggle_play,
            "frame_back": lambda: self.step_frames(-1),
            "frame_fwd": lambda: self.step_frames(1),
            "jump_back": lambda: self.step_seconds(-config.JUMP_SECONDS),
            "jump_fwd": lambda: self.step_seconds(config.JUMP_SECONDS),
            "big_back": lambda: self.step_seconds(-config.BIG_JUMP_SECONDS),
            "big_fwd": lambda: self.step_seconds(config.BIG_JUMP_SECONDS),
            "go_start": lambda: self.seek(0),
            "go_end": lambda: self.seek(self.info.duration if self.info else 0),
            "set_in": self.set_in,
            "set_out": self.set_out,
            "go_in": lambda: self.go_range("in"),
            "go_out": lambda: self.go_range("out"),
            "preview": self.preview_range,
            "save": self.save_range,
            "add_mark": self.add_mark,
            "add_range": self.add_range_to_pack,
            "zoom_in": self.timeline.zoom_in,
            "zoom_out": self.timeline.zoom_out,
            "zoom_fit": self.timeline.zoom_fit,
            "undo": self.undo,
            "redo": self.redo,
        }
        bindings, repeat = {}, []
        for name, keys in config.HOTKEYS.items():
            if name not in actions:
                continue
            for key in keys:
                bindings[key] = actions[name]
                if name in ("frame_back", "frame_fwd", "jump_back", "jump_fwd", "big_back",
                            "big_fwd", "zoom_in", "zoom_out"):
                    repeat.append(key)
        # по физическим клавишам — работает на любой раскладке (см. hotkeys.py)
        self.hotkeys = HotkeyFilter(self, bindings, repeat)
        QApplication.instance().installEventFilter(self.hotkeys)

    def _restore_settings(self):
        self.volume.setValue(int(self.settings.value("volume", 80)))
        self.folder_edit.setText(self.settings.value("out_dir", "") or "")
        mode = self.settings.value("mode", config.DEFAULT_MODE)
        for b in self.mode_group.buttons():
            if b.property("mode") == mode:
                b.setChecked(True)
        if not self.mode_group.checkedButton():
            self.mode_group.buttons()[0].setChecked(True)
        fmt = self.settings.value("format", config.OUTPUT_CONTAINER)
        i = self.format_box.findData(fmt)
        self.format_box.setCurrentIndex(max(0, i))
        self.search_limit.setValue(int(self.settings.value("search_limit", 30)))

    def closeEvent(self, e):
        if self.task_thread is not None:
            if QMessageBox.question(self, "Нарезчик",
                                    "Идёт сохранение. Прервать и закрыть программу?") \
                    != QMessageBox.Yes:
                e.ignore()
                return
            CANCEL.set()
            try:   # результат уже никому не нужен
                self.task_worker.finished.disconnect()
                self.task_worker.failed.disconnect()
            except (RuntimeError, TypeError):
                pass
            self.task_thread.quit()
            self.task_thread.wait(15000)
        updater.STOP.set()           # прервать недокачанное обновление
        self._stop_update_worker()
        self._save_state()           # пока плеер жив — запомнить место в фильме
        self.video.shutdown()
        if FROZEN and updater.pending():
            updater.apply_on_exit()  # скачанное обновление ставим при закрытии
        super().closeEvent(e)

    def _remember_film(self):
        """Запомнить в проекте фильма отрезок [ ] и место плейхеда."""
        if not self.info or not self.project.film:
            return
        self.project.in_t, self.project.out_t = self.in_t, self.out_t
        try:
            self.project.position = round(self.now(), 4)
        except Exception:
            pass
        self._save_export_settings()

    def _save_state(self):
        """Запомнить настройки окна (при закрытии и перед обновлением)."""
        self._remember_film()
        self.settings.setValue("volume", self.volume.value())
        self.settings.setValue("out_dir", self.folder_edit.text())
        self.settings.setValue("mode", self.current_mode())
        self.settings.setValue("format", self.format_box.currentData())
        self.settings.setValue("search_limit", self.search_limit.value())
        self.settings.sync()

    # ==================================================================
    #  Открытие файла
    # ==================================================================

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        urls = e.mimeData().urls()
        if urls:
            self.open_file(urls[0].toLocalFile())

    def choose_file(self):
        start = self.settings.value("last_dir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Открыть видео", start, VIDEO_FILTER)
        if path:
            self.open_file(path)

    def open_file(self, path):
        if self.task_thread is not None:
            QMessageBox.information(self, "Нарезчик", "Дождитесь окончания сохранения "
                                    "(или нажмите «Отмена»), потом откройте другой файл.")
            return
        path = Path(path)
        try:
            info = probe(path)
        except ToolError as e:
            self._error("Не удалось открыть файл", str(e), e.details)
            return
        if info.video is None:
            self._error("Не удалось открыть файл", "В файле нет видео.")
            return
        self._remember_film()
        self.settings.setValue("last_dir", str(path.parent))
        self.settings.setValue("last_file", str(path))
        self.info = info
        self.in_t = self.out_t = None
        self.preview_until = None
        self.preview_queue = []
        self.setWindowTitle(f"Нарезчик {self.version} — {path.name}")
        self.video_label.setText(info.video_summary())
        self.timeline.set_media(info.duration, info.fps, path.name)
        self._update_range()

        self.audio_list.clear()
        for n, a in enumerate(info.audio, 1):
            it = QListWidgetItem(a.label(n))
            it.setData(Qt.UserRole, a.index)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            # по умолчанию включена дорожка "по умолчанию" (или первая)
            default = a.default or (n == 1 and not any(x.default for x in info.audio))
            it.setCheckState(Qt.Checked if default else Qt.Unchecked)
            self.audio_list.addItem(it)
        self.subs_list.clear()
        for n, s in enumerate(info.subs, 1):
            it = QListWidgetItem(s.label(n))
            it.setData(Qt.UserRole, s.index)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            self.subs_list.addItem(it)
        if not info.subs:
            it = QListWidgetItem("нет")
            it.setFlags(Qt.NoItemFlags)
            self.subs_list.addItem(it)

        # отметки и сценпак этого фильма (если с ним уже работали)
        self.project = Project.load(path)
        self._load_pack_ui()
        # отрезок [ ] и место, где остановились в прошлый раз
        self.in_t, self.out_t = self.project.in_t, self.project.out_t
        self._update_range()
        self._restore_pos = self.project.position or 0.0

        self.preview_track.clear()
        self.video.load(path)
        self.video.setFocus()     # клавиши — плееру, а не полю «Начало»
        if self.project.marks or self.project.shots:
            self.status.setText(f"Сценпак «{self.project.pack.name}» готов к продолжению: "
                                f"отметок {len(self.project.marks)}, "
                                f"планов {len(self.project.shots)}.")
        else:
            self.status.setText("")
        self.progress.setValue(0)

    # ==================================================================
    #  Плеер
    # ==================================================================

    def now(self):
        """Текущее время (шкала движка) = время кадра на экране."""
        return self.video.position() + self.offset

    def settled_now(self):
        """
        Как now(), но если плеер ещё выполняет переход (во время перехода mpv
        сообщает время цели, а не кадра на экране) — сначала дождаться его.
        Используется для I / O / M, чтобы метка встала ровно на видимый кадр.
        """
        deadline = time.monotonic() + 3.0
        while self.video.seek_busy() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        return self.now()

    def _stop_preview(self):
        self.preview_until = None
        self.preview_queue = []
        self.preview_pending = None

    def toggle_play(self):
        if not self.info:
            return
        self._stop_preview()
        self.video.toggle()

    def seek(self, t, exact=True):
        """t — время движка, сек."""
        if not self.info:
            return
        t = max(0.0, min(self.info.duration, t))
        self.video.seek(t - self.offset, exact=exact)

    def _timeline_seek(self, t, final):
        if not self.info:
            return
        self._stop_preview()
        self._step_base = None
        # −полкадра: плеер показывает первый кадр с временем >= цели,
        # так на экране будет кадр, ближайший к курсору
        t = max(0.0, min(self.info.duration, t)) - 0.5 / self.info.fps - self.offset
        if final:
            self.video.seek(t, exact=True)
        else:
            self.video.scrub(t)   # пока тянут мышью

    def step_frames(self, n):
        """
        Шаг на n кадров. Если клавишу держат, шаги не копятся в очередь:
        плеер сразу идёт к нужному кадру (переход точный — к кадру с временем >= цели).
        """
        if not self.info:
            return
        self._stop_preview()
        self.video.pause()
        fd = 1.0 / self.info.fps
        base = self._step_base if (self._step_base is not None and self.video.seek_busy()) \
            else self.now()
        frame = max(0.0, min(self.info.duration - fd, base + n * fd))
        self._step_base = frame
        self.timeline.hold_position(frame)
        self.video.seek(frame - 0.5 * fd - self.offset, exact=True)

    def step_seconds(self, sec):
        self.seek(self.now() + sec)

    def _on_loaded(self):
        # mpv и ffprobe могут считать "начало файла" по-разному (например,
        # от первого видеокадра или от первого звукового) — сводим к одной шкале
        self.offset = self.video.start_time() - self.info.start_time
        self._fill_preview_tracks()
        pos = getattr(self, "_restore_pos", 0.0)
        if pos and self.info and 0 < pos < self.info.duration:
            self.timeline.hold_position(pos)
            self.seek(pos)
            self.timeline.view_start = pos - self.timeline.view_len / 2
            self.timeline._clamp_view()
        self._restore_pos = 0.0

    def _on_position(self, pos):
        t = pos + self.offset
        # пока плеер выполняет переход, он сообщает время цели, а не кадра на экране —
        # курсор в это время стоит там, куда его поставили
        if not self.video.seek_busy():
            self.timeline.set_position(t, follow=not self.video.is_paused())
        if self.preview_pending is not None:
            start, until = self.preview_pending
            if abs(t - start) < 0.5:        # плеер уже перешёл к началу куска
                self.preview_pending = None
                self.preview_until = until
            return
        if self.preview_until is not None and t >= self.preview_until:
            if self.preview_queue:
                self._play_piece(*self.preview_queue.pop(0))
            else:
                self.preview_until = None
                self.video.pause()

    def _play_piece(self, start, until):
        self.preview_until = None
        self.preview_pending = (start, until)
        self.seek(start)
        self.video.play()

    def _on_duration(self, _):
        pass

    def _on_paused(self, paused):
        self.play_btn.setText("▶" if paused else "⏸")

    def _fill_preview_tracks(self):
        self.preview_track.blockSignals(True)
        self.preview_track.clear()
        for n, tr in enumerate(self.video.audio_tracks()):
            if self.info and n < len(self.info.audio):
                label = self.info.audio[n].label(n + 1)
            else:
                label = f"Дорожка {n + 1}"
            self.preview_track.addItem(label, tr.get("id"))
            if tr.get("selected"):
                self.preview_track.setCurrentIndex(n)
        self.preview_track.blockSignals(False)

    def _preview_track_changed(self, i):
        track_id = self.preview_track.itemData(i)
        if track_id is not None:
            self.video.set_audio_track(track_id)

    # ==================================================================
    #  Отмена / возврат (Ctrl+Z / Ctrl+Shift+Z, как в AE)
    # ==================================================================

    def _snapshot(self):
        """Всё, что можно отменить: отрезок, отметки и планы сценпака."""
        return (self.in_t, self.out_t, list(self.project.marks),
                [Shot(s.start, s.end, s.name) for s in self.project.shots])

    def _same(self, a, b):
        return (a[0], a[1], a[2], [(s.start, s.end, s.name) for s in a[3]]) ==                (b[0], b[1], b[2], [(s.start, s.end, s.name) for s in b[3]])

    def _commit(self, label, before):
        """Записать в историю, если действие что-то поменяло."""
        if before is None or self._same(before, self._snapshot()):
            return
        self.undo_stack.append((label, before))
        del self.undo_stack[:-200]
        self.redo_stack.clear()

    def _restore(self, snap):
        self.in_t, self.out_t = snap[0], snap[1]
        self.project.marks = list(snap[2])
        self.project.shots = [Shot(s.start, s.end, s.name) for s in snap[3]]
        self.project.save()
        self._update_range()
        self._refresh_marks()
        self._refresh_pack()

    def _history_step(self, src, dst, verb):
        if not self.info:
            return
        if self.task_thread is not None:
            self.status.setText("Дождитесь окончания задачи, потом отменяйте.")
            return
        if not src:
            self.status.setText("Нечего отменять." if verb == "Отменено" else "Нечего возвращать.")
            return
        label, snap = src.pop()
        dst.append((label, self._snapshot()))
        self._restore(snap)
        self.status.setText(f"{verb}: {label}")

    def undo(self):
        self._history_step(self.undo_stack, self.redo_stack, "Отменено")

    def redo(self):
        self._history_step(self.redo_stack, self.undo_stack, "Возвращено")

    def _range_drag_started(self):
        self._range_before = self._snapshot()

    def _range_drag_finished(self):
        self._commit("сдвиг отрезка", self._range_before)
        self._range_before = None

    # ==================================================================
    #  Отрезок
    # ==================================================================

    def set_in(self):
        if not self.info:
            return
        before = self._snapshot()
        self.in_t = self.settled_now()
        if self.out_t is not None and self.out_t < self.in_t:
            self.out_t = None
        self._update_range()
        self._commit("начало отрезка", before)

    def set_out(self):
        if not self.info:
            return
        before = self._snapshot()
        self.out_t = self.settled_now()
        if self.in_t is not None and self.in_t > self.out_t:
            self.in_t = None
        self._update_range()
        self._commit("конец отрезка", before)

    def add_range_to_pack(self):
        """Отрезок [ ] → план в текущем сценпаке (как найденные по отметкам)."""
        if not self.info:
            return
        if self.in_t is None or self.out_t is None:
            self.status.setText("Сначала поставьте начало (Q) и конец (E) отрезка.")
            return
        if self.task_thread is not None:
            self.status.setText("Дождитесь окончания задачи.")
            return
        fd = 1.0 / self.info.fps
        start = self.in_t
        end = self.out_t + fd           # план кончается перед следующим кадром
        if any(abs(s.start - start) < fd / 2 and abs(s.end - end) < fd / 2
               for s in self.project.shots):
            self.status.setText("Этот отрезок уже есть в сценпаке.")
            return
        before = self._snapshot()
        name = f"План {self.project.next_shot_number():02d}"
        self.project.shots.append(Shot(start=start, end=end, name=name))
        self.in_t = self.out_t = None   # скобки убираем — можно ставить следующий
        self.project.save()
        self._update_range()
        self._refresh_pack(select=len(self.project.shots) - 1)
        self._commit("отрезок в сценпак", before)
        self.status.setText(f"{name} добавлен в сценпак «{self.project.pack.name}» "
                            f"({format_time(end - start)[3:]}). Всего планов: "
                            f"{len(self.project.shots)}. Ctrl+Z — отменить.")

    def clear_range(self):
        before = self._snapshot() if self.info else None
        self.in_t = self.out_t = None
        self._update_range()
        self._commit("сброс отрезка", before)

    def go_range(self, which):
        t = self.in_t if which == "in" else self.out_t
        if t is None:
            return
        self.video.pause()
        self.seek(t)

    def preview_range(self):
        if not self.info:
            return
        self._stop_preview()
        start = self.in_t if self.in_t is not None else self.now()
        until = self.out_t + 0.5 / self.info.fps if self.out_t is not None else self.info.duration
        self._play_piece(start, until)

    def _on_timeline_range(self, a, b):
        self.in_t, self.out_t = a, b
        self._update_range(from_timeline=True)

    def _edit_time(self, edit, which):
        self.video.setFocus()   # чтобы горячие клавиши снова работали
        text = edit.text().strip()
        value = None
        if text:
            try:
                value = parse_time(text)
            except ValueError:
                self._update_range()
                return
        before = self._snapshot() if self.info else None
        if which == "in":
            self.in_t = value
        else:
            self.out_t = value
        self._update_range()
        self._commit("время отрезка", before)

    def _update_range(self, from_timeline=False):
        self.in_edit.setText(format_time(self.in_t) if self.in_t is not None else "")
        self.out_edit.setText(format_time(self.out_t) if self.out_t is not None else "")
        if not from_timeline:
            self.timeline.set_range(self.in_t, self.out_t)
        a, b = self._range_seconds()
        # +1 кадр: последний кадр входит в отрезок
        self.dur_label.setText(format_time(b - a + 1 / self.info.fps)
                               if self.info and b >= a else "—")

    def _range_seconds(self):
        if not self.info:
            return 0.0, 0.0
        a = self.in_t if self.in_t is not None else 0.0
        b = self.out_t if self.out_t is not None else self.info.duration
        return a, b

    # ==================================================================
    #  Отбор планов (отметки)
    # ==================================================================

    def add_mark(self):
        if not self.info:
            return
        before = self._snapshot()
        msg = self.project.add_mark(self.settled_now(), self.info.fps)
        self._commit("отметка", before)
        self.project.save()
        self._refresh_marks()
        self.status.setText(msg)

    def go_to_mark(self, i):
        if 0 <= i < len(self.project.marks):
            self._stop_preview()
            self.video.pause()
            self.seek(self.project.marks[i])

    def delete_mark(self, i):
        if 0 <= i < len(self.project.marks):
            before = self._snapshot()
            del self.project.marks[i]
            self._commit("удаление отметки", before)
            self.project.save()
            self._refresh_marks()

    def delete_selected_mark(self):
        it = self.marks_tree.currentItem()
        if it is not None:
            self.delete_mark(self.marks_tree.indexOfTopLevelItem(it))

    def clear_marks(self):
        if self.project.marks and QMessageBox.question(
                self, "Отметки", "Удалить все отметки?") == QMessageBox.Yes:
            before = self._snapshot()
            self.project.marks = []
            self._commit("очистка отметок", before)
            self.project.save()
            self._refresh_marks()

    def _refresh_marks(self):
        self.marks_tree.clear()
        fps = self.info.fps if self.info else 25.0
        for n, t in enumerate(self.project.marks, 1):
            QTreeWidgetItem(self.marks_tree, [f"{n:02d}", str(int(round(t * fps))),
                                              timecode(t, fps)])
        self.timeline.set_marks(self.project.marks)
        self.tabs.setTabText(1, f"Отбор планов ({len(self.project.marks)})")

    def build_pack(self):
        if not self.info or self.task_thread is not None:
            return
        if not self.project.marks:
            QMessageBox.information(self, "Сценпак",
                                    "Отметь хотя бы один момент внутри фильма (клавиша W).")
            return
        limit = float(self.search_limit.value())
        info, project = self.info, self.project
        before = self._snapshot()
        self.status.setText("Поиск склеек рядом с отметками…")

        def job(progress, status):
            return build_shots(info, project, limit, on_status=status)

        def done(result):
            added, unresolved = result
            if project is self.project:
                self._commit("сбор планов", before)
            self._refresh_marks()
            self._refresh_pack()
            text = f"Добавлено планов: {added}."
            if unresolved:
                times = ", ".join(timecode(t, self.info.fps) for t in unresolved[:6])
                more = "…" if len(unresolved) > 6 else "."
                QMessageBox.warning(
                    self, "Сценпак",
                    f"Не удалось найти обе границы для отметок ({len(unresolved)}) "
                    f"в пределах {int(limit)} сек.: {times}{more}\n"
                    f"Увеличь лимит поиска для более длинных планов.")
                text += f" Осталось отметок: {len(unresolved)}."
            self.status.setText(text)
            if added:
                self.tabs.setCurrentIndex(2)

        self._run_task(job, done, buttons=[self.build_btn, self.pack_box])

    # ==================================================================
    #  Сценпак
    # ==================================================================

    def _refresh_pack(self, select=-1):
        self.pack_tree.blockSignals(True)
        self.pack_tree.clear()
        fps = self.info.fps if self.info else 25.0
        for s in self.project.shots:
            QTreeWidgetItem(self.pack_tree, [s.name, timecode(s.start, fps),
                                             timecode(s.end, fps), f"{s.length:.2f} с"])
        if 0 <= select < self.pack_tree.topLevelItemCount():
            self.pack_tree.setCurrentItem(self.pack_tree.topLevelItem(select))
        self.pack_tree.blockSignals(False)
        self.timeline.set_shots([(s.start, s.end, s.name) for s in self.project.shots], select)
        total = sum(s.length for s in self.project.shots)
        self.tabs.setTabText(2, f"Сценпак ({len(self.project.shots)}) и экспорт")
        if hasattr(self, "pack_box") and 0 <= self.project.current < self.pack_box.count():
            self.pack_box.setItemText(self.project.current,
                                      f"{self.project.pack.name}  ({len(self.project.shots)} пл.)")
        self.export_btn.setText(f"💾  Экспортировать все планы ({len(self.project.shots)}, "
                                f"{format_time(total)[:8]})")

    def _selected_shot(self):
        it = self.pack_tree.currentItem()
        return self.pack_tree.indexOfTopLevelItem(it) if it is not None else -1

    def _pack_selection_changed(self):
        i = self._selected_shot()
        self.timeline.set_shots([(s.start, s.end, s.name) for s in self.project.shots], i)

    def _select_shot(self, i):
        self.pack_tree.blockSignals(True)
        if 0 <= i < self.pack_tree.topLevelItemCount():
            self.pack_tree.setCurrentItem(self.pack_tree.topLevelItem(i))
        self.pack_tree.blockSignals(False)
        if 0 <= i < len(self.project.shots):
            self._stop_preview()
            self.video.pause()
            self.seek(self.project.shots[i].start)

    def preview_shot(self, i):
        if not self.info or not (0 <= i < len(self.project.shots)):
            return
        s = self.project.shots[i]
        self._stop_preview()
        self._select_shot(i)
        self._play_piece(s.start, s.end - 0.5 / self.info.fps)

    def preview_pack(self):
        if not self.info or not self.project.shots:
            return
        fd = 1.0 / self.info.fps
        pieces = [(s.start, s.end - 0.5 * fd) for s in self.project.shots]
        self._stop_preview()
        self.preview_queue = pieces[1:]
        self._play_piece(*pieces[0])

    def _shot_trim_started(self, i):
        self._stop_preview()
        self.video.pause()
        self._trim_before = self._snapshot()

    def _shot_trimmed(self, i, start, end):
        """Край плана перетащили на дорожке сценпака — план стал длиннее/короче."""
        if not (0 <= i < len(self.project.shots)) or self.task_thread is not None:
            self._refresh_pack(select=i)
            return
        shot = self.project.shots[i]
        shot.start, shot.end = start, end
        self.project.save()
        self._refresh_pack(select=i)
        self._commit("изменение плана", getattr(self, "_trim_before", None))
        self.status.setText(f"{shot.name}: {timecode(start, self.info.fps)} → "
                            f"{timecode(end, self.info.fps)} ({end - start:.2f} с). "
                            f"Ctrl+Z — вернуть.")

    def delete_shot(self, i):
        if 0 <= i < len(self.project.shots):
            before = self._snapshot()
            del self.project.shots[i]
            self._commit("удаление плана", before)
            self.project.save()
            self._refresh_pack()

    def clear_pack(self):
        if self.project.shots and QMessageBox.question(
                self, "Сценпак", "Удалить все планы из сценпака?") == QMessageBox.Yes:
            before = self._snapshot()
            self.project.shots = []
            self._commit("очистка сценпака", before)
            self.project.save()
            self._refresh_pack()

    def choose_export_dir(self):
        start = self.export_dir.text() or (str(self.info.path.parent) if self.info else "")
        d = QFileDialog.getExistingDirectory(self, "Куда сохранить файлы сценпака?", start)
        if d:
            self.export_dir.setText(d)
            self._save_export_settings()

    # ---------- несколько сценпаков (персонажей) ----------
    def _default_export_name(self):
        pack = self.project.pack
        if pack.export_name:
            return pack.export_name
        if re.fullmatch(r"Сценпак \d+", pack.name) and self.info:
            return self.info.path.stem      # имя не задано — как раньше, по фильму
        return pack.name

    def _load_pack_ui(self):
        """Показать текущий сценпак: список, отметки, планы, имя и папку экспорта."""
        self.pack_box.blockSignals(True)
        self.pack_box.clear()
        for p in self.project.packs:
            self.pack_box.addItem(f"{p.name}  ({len(p.shots)} пл.)")
        self.pack_box.setCurrentIndex(self.project.current)
        self.pack_box.blockSignals(False)
        self.export_name.setText(self._default_export_name())
        self.export_dir.setText(self.project.export_dir
                                or self.settings.value("export_dir", "") or "")
        self.undo_stack.clear()     # история — своя для каждого сценпака
        self.redo_stack.clear()
        self._refresh_marks()
        self._refresh_pack()

    def _pack_busy(self):
        if self.task_thread is not None:
            QMessageBox.information(self, "Сценпак", "Дождитесь окончания задачи.")
            return True
        return not self.info

    def _pack_switch(self, i):
        if i < 0 or i == self.project.current:
            return
        if self._pack_busy():
            self.pack_box.blockSignals(True)
            self.pack_box.setCurrentIndex(self.project.current)
            self.pack_box.blockSignals(False)
            return
        self._save_export_settings()
        self.project.current = i
        self.project.save()
        self._load_pack_ui()
        self.status.setText(f"Сценпак «{self.project.pack.name}»: отметок "
                            f"{len(self.project.marks)}, планов {len(self.project.shots)}.")

    def _ask_pack_name(self, title, text):
        name, ok = QInputDialog.getText(self, title, "Название (например, имя персонажа):",
                                        text=text)
        name = name.strip()
        if not ok or not name:
            return None
        if INVALID_NAME.search(name):
            QMessageBox.warning(self, "Сценпак", "В названии есть символы, запрещённые в "
                                                 "именах файлов Windows.")
            return None
        return name

    def new_pack(self):
        if self._pack_busy():
            return
        name = self._ask_pack_name("Новый сценпак", self.project.free_name())
        if not name:
            return
        self._save_export_settings()
        self.project.add_pack(name)
        self.project.save()
        self._load_pack_ui()
        self.tabs.setCurrentIndex(1)
        self.status.setText(f"Новый сценпак «{name}». Отмечайте кадры клавишей W — старые "
                            f"планы остались в своём сценпаке.")
        self.video.setFocus()

    def rename_pack(self):
        if self._pack_busy():
            return
        pack = self.project.pack
        name = self._ask_pack_name("Переименовать сценпак", pack.name)
        if not name or name == pack.name:
            return
        self._save_export_settings()
        if not pack.export_name or pack.export_name == pack.name:
            pack.export_name = name           # имя файлов идёт за названием
        pack.name = name
        self.project.save()
        self._load_pack_ui()
        self.video.setFocus()

    def delete_pack(self):
        if self._pack_busy():
            return
        pack = self.project.pack
        what = (f"Удалить сценпак «{pack.name}» ({len(pack.marks)} отметок, "
                f"{len(pack.shots)} планов)?\nУже экспортированные файлы останутся.")
        if QMessageBox.question(self, "Сценпак", what) != QMessageBox.Yes:
            return
        self.project.delete_pack(self.project.current)
        self.project.save()
        self._load_pack_ui()

    def _save_export_settings(self):
        if self.project.film:
            self.project.export_name = self.export_name.text().strip()
            self.project.export_dir = self.export_dir.text().strip()
            self.project.save()
            if self.project.export_dir:
                self.settings.setValue("export_dir", self.project.export_dir)

    def export_pack(self):
        if not self.info or self.task_thread is not None:
            return
        shots = list(self.project.shots)
        if not shots:
            QMessageBox.information(self, "Экспорт", "Сначала собери планы в сценпак.")
            return
        base = self.export_name.text().strip()
        folder = self.export_dir.text().strip()
        if not base or INVALID_NAME.search(base):
            QMessageBox.warning(self, "Экспорт",
                                "Введи имя файлов без символов, запрещённых в именах Windows.")
            return
        if not folder:
            self.choose_export_dir()
            folder = self.export_dir.text().strip()
            if not folder:
                return
        folder = Path(folder)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, "Экспорт", f"Не удалось создать папку: {e}")
            return
        self._save_export_settings()
        info = self.info
        audio, subs = self._checked(self.audio_list), self._checked(self.subs_list)
        mode, container = self.current_mode(), self.format_box.currentData()
        fd = 1.0 / info.fps

        def job(progress, status):
            first = next_file_number(folder, base)
            results, notes = [], []
            try:
                export_all(first, results, notes, progress, status)
            except Cancelled:
                if not results:
                    raise
                notes.insert(0, f"Экспорт отменён — успели сохраниться {len(results)} "
                                f"из {len(shots)} файлов.")
            return first, results, notes

        def export_all(first, results, notes, progress, status):
            for k, s in enumerate(shots):
                status(f"Экспорт: {s.name} → «{base} {first + k}» ({k + 1} из {len(shots)})…")
                res = cut(CutJob(info=info, start=s.start, end=s.end - 0.5 * fd,
                                 audio=audio, subs=subs, mode=mode, out_dir=folder,
                                 out_name=f"{base} {first + k}", container=container),
                          on_progress=lambda p, k=k: progress((k + p) / len(shots)),
                          log=lambda _m: None)
                results.append(res)
                for n in res.notes:
                    if n not in notes:
                        notes.append(n)

        def done(result):
            first, results, notes = result
            self.progress.setValue(1000)
            self.last_result = results[-1].path if results else None
            size = sum(r.path.stat().st_size for r in results) / 1024 / 1024
            size = f"{size:.1f}" if size < 10 else f"{size:.0f}"
            mark = "⏹" if notes and notes[0].startswith("Экспорт отменён") else "✅ Готово ·"
            text = (f"{mark} {len(results)} файлов · номера с {first} · {size} МБ<br>"
                    f"<a href='folder'>Открыть папку</a>")
            for n in notes:
                text += f"<br>ℹ️ {n}"
            text += "<br>Для другого персонажа нажмите «+ Новый» рядом со сценпаком."
            self.status.setText(text)

        self._run_task(job, done, buttons=[self.export_btn, self.save_btn, self.build_btn,
                                           self.pack_box])

    # ==================================================================
    #  Сохранение отрезка
    # ==================================================================

    def current_mode(self):
        b = self.mode_group.checkedButton()
        return b.property("mode") if b else config.DEFAULT_MODE

    def choose_folder(self):
        start = self.folder_edit.text() or (str(self.info.path.parent) if self.info else "")
        d = QFileDialog.getExistingDirectory(self, "Папка для отрезков", start)
        if d:
            self.folder_edit.setText(d)

    def _checked(self, lst):
        out = []
        for i in range(lst.count()):
            it = lst.item(i)
            if it.flags() & Qt.ItemIsUserCheckable and it.checkState() == Qt.Checked:
                out.append(it.data(Qt.UserRole))
        return out

    def save_range(self):
        if not self.info:
            self.choose_file()
            return
        if self.task_thread is not None:
            return
        if self.in_t is None and self.out_t is None:
            QMessageBox.information(self, "Нарезчик",
                                    "Поставьте начало (I) и конец (O) отрезка.")
            return
        a, b = self._range_seconds()
        if b < a:
            QMessageBox.warning(self, "Нарезчик", "Конец отрезка должен быть позже начала.")
            return
        job_data = CutJob(info=self.info, start=a, end=b,
                          audio=self._checked(self.audio_list),
                          subs=self._checked(self.subs_list), mode=self.current_mode(),
                          out_dir=Path(self.folder_edit.text().strip() or self.info.path.parent),
                          container=self.format_box.currentData())

        def job(progress, status):
            return cut(job_data, on_progress=progress, log=lambda _m: None)

        def done(res):
            self.progress.setValue(1000)
            size = res.path.stat().st_size / 1024 / 1024
            text = (f"✅ Готово: <b>{res.path.name}</b> ({size:.1f} МБ)<br>"
                    f"{format_time(res.real_start)} → {format_time(res.real_end)}<br>"
                    f"<a href='folder'>Открыть папку</a> · <a href='file'>Открыть файл</a>")
            for n in res.notes:
                text += f"<br>ℹ️ {n}"
            self.last_result = res.path
            self.status.setText(text)

        self.status.setText("Сохраняю…")
        self._run_task(job, done, buttons=[self.save_btn, self.export_btn, self.build_btn])

    # ==================================================================
    #  Фоновые задачи
    # ==================================================================

    # Важно: сигналы фонового потока подключаем к МЕТОДАМ окна — тогда Qt выполняет
    # их в главном потоке. Обычная функция выполнилась бы в фоновом потоке,
    # а трогать окно оттуда нельзя (на Windows это приводит к вылетам).
    def _run_task(self, fn, on_done, buttons=()):
        self._task_buttons = list(buttons)
        self._task_on_done = on_done
        CANCEL.clear()
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        for b in self._task_buttons:
            b.setEnabled(False)
        self.progress.setValue(0)
        self.task_thread = QThread(self)
        self.task_worker = TaskWorker(fn)
        self.task_worker.moveToThread(self.task_thread)
        self.task_thread.started.connect(self.task_worker.run)
        self.task_worker.progress.connect(self._task_progress)
        self.task_worker.status.connect(self.status.setText)
        self.task_worker.finished.connect(self._task_ok)
        self.task_worker.failed.connect(self._task_fail)
        self.task_thread.start()

    def _task_progress(self, p):
        self.progress.setValue(int(p * 1000))

    def _task_finish(self):
        self.task_thread.quit()
        self.task_thread.wait()
        self.task_thread = None
        self.task_worker = None
        self.cancel_btn.hide()
        for b in self._task_buttons:
            b.setEnabled(True)

    def _task_ok(self, result):
        self._task_finish()
        self._task_on_done(result)

    def _task_fail(self, msg, details):
        self._task_finish()
        self.progress.setValue(0)
        if msg == "Отменено":
            self.status.setText("⏹ Отменено.")
            return
        self.status.setText(f"❌ {msg}")
        self._error("Ошибка", msg, details)

    def cancel_task(self):
        if self.task_thread is not None:
            CANCEL.set()
            self.cancel_btn.setEnabled(False)
            self.status.setText("Отменяю…")

    def _open_link(self, which):
        path = self.last_result
        if not path:
            return
        if sys.platform.startswith("win"):
            if which == "folder":
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                os.startfile(str(path))
        else:
            target = path.parent if which == "folder" else path
            subprocess.Popen(["xdg-open" if sys.platform != "darwin" else "open", str(target)])

    def _error(self, title, text, details=""):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(title)
        box.setText(text)
        if details:
            box.setDetailedText(details)
        box.exec()

    # ==================================================================
    #  Обновления
    # ==================================================================

    def _run_update_worker(self, worker, method):
        self.upd_thread = QThread(self)
        self.upd_worker = worker
        worker.moveToThread(self.upd_thread)
        worker.found.connect(self._upd_found)
        worker.failed.connect(self._upd_failed)
        worker.installed.connect(self._upd_installed)
        worker.progress.connect(self._upd_progress if FROZEN else self._task_progress)
        self.upd_thread.started.connect(getattr(worker, method))
        self.upd_thread.start()

    def _stop_update_worker(self):
        if self.upd_thread:
            self.upd_thread.quit()
            self.upd_thread.wait()
            self.upd_thread = None

    def check_updates(self, silent=True):
        if self.upd_thread:
            return
        if not config.UPDATE_REPO:
            if not silent:
                QMessageBox.information(self, "Обновления",
                                        "Обновления не настроены (UPDATE_REPO в app/config.py).")
            return
        self._upd_silent = silent
        self._run_update_worker(UpdateWorker(), "check")

    def _upd_found(self, rel):
        self._stop_update_worker()
        if rel is None:
            if not self._upd_silent:
                QMessageBox.information(self, "Обновления",
                                        f"У вас последняя версия ({self.version}).")
            return
        if FROZEN:
            self._start_bg_download(rel)    # без вопросов: качаем в фоне, потом полоска
        else:
            self._offer_update(rel)

    def _upd_failed(self, msg):
        self._stop_update_worker()
        if getattr(self, "_upd_installing", False):
            self._upd_installing = False
            if FROZEN:
                self.upd_banner.hide()
                if not self._upd_silent:
                    QMessageBox.warning(self, "Обновление", f"Не удалось скачать обновление:\n{msg}")
                return
            self.status.setText("")
            QMessageBox.warning(self, "Обновление", f"Не удалось обновиться:\n{msg}")
        elif not self._upd_silent:
            QMessageBox.warning(self, "Обновления", f"Не удалось проверить обновления:\n{msg}")

    def _offer_update(self, rel):
        box = QMessageBox(self)
        box.setWindowTitle("Доступно обновление")
        box.setIcon(QMessageBox.Information)
        box.setText(f"Вышла новая версия <b>{rel.version}</b> (у вас {self.version}).")
        if rel.notes:
            box.setInformativeText("Что нового:\n" + rel.notes[:1500])
        upd = box.addButton("Обновить сейчас", QMessageBox.AcceptRole)
        box.addButton("Позже", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not upd:
            return
        if self.task_thread is not None:
            QMessageBox.information(self, "Обновление",
                                    "Дождитесь окончания сохранения и попробуйте снова.")
            return
        self.status.setText(f"Скачиваю обновление {rel.version}…")
        self.progress.setValue(0)
        self._upd_installing = True
        self._upd_release = rel
        self._run_update_worker(UpdateWorker(rel), "install")

    # ---------- установленная программа: обновление в фоне ----------
    def _start_bg_download(self, rel):
        self._upd_release = rel
        self._upd_installing = True
        mb = updater.update_size(rel) / 1e6
        self._upd_text = f"Скачиваю обновление {rel.version}" + (f" ({mb:.0f} МБ)" if mb >= 1
                                                                else f" ({mb:.1f} МБ)" if mb else "")
        self.upd_label.setText(self._upd_text + "…")
        self.upd_restart_btn.hide()
        self.upd_later_btn.hide()
        self.upd_banner.setVisible(not self._upd_silent)   # при запуске — молча, до готовности
        self._run_update_worker(UpdateWorker(rel), "install")

    def _upd_progress(self, p):
        if self.upd_banner.isVisible() and self._upd_installing:
            self.upd_label.setText(f"{self._upd_text}… {int(p * 100)}%")

    def auto_update(self) -> bool:
        """Ставить обновления сами, без вопросов (по умолчанию — да)."""
        v = self.settings.value("auto_update", True)
        return v in (True, "true", "1", 1)

    def _periodic_update_check(self):
        if self.upd_thread is None and not updater.pending():
            self.check_updates(silent=True)

    def _upd_ready(self):
        if self.auto_update() and self._upd_silent:
            self.upd_banner.hide()
            fresh = time.monotonic() - getattr(self, "_started", 0) < 25
            if (fresh and updater._PENDING_PATCH and self.task_thread is None
                    and QApplication.activeModalWidget() is None):
                # только что запустились — сразу перезапуск новой версией (2–3 с);
                # фильм, место и сценпак откроются те же
                self.upd_label.setText(f"Обновляю Нарезчик до {self._upd_release.version}…")
                self.upd_restart_btn.hide()
                self.upd_later_btn.hide()
                self.upd_banner.show()
                updater.log(f"автоперезапуск для {self._upd_release.version}")
                QTimer.singleShot(700, self._upd_restart_now)
                return
            # уже работаете — поставится само при закрытии (или при следующем запуске)
            self.status.setText(f"Обновление {self._upd_release.version} скачано — установится "
                                f"само, когда закроете программу.")
            return
        rel = self._upd_release
        notes = rel.notes.replace("\n", " ").strip()
        if len(notes) > 160:
            notes = notes[:157] + "…"
        self.upd_label.setText(f"<b>Готова новая версия {rel.version}</b> (у вас {self.version})"
                               + (f" — {notes}" if notes else ""))
        self.upd_restart_btn.show()
        self.upd_later_btn.show()
        self.upd_banner.show()

    def _upd_restart_now(self):
        if self.task_thread is not None:
            QMessageBox.information(self, "Обновление",
                                    "Дождитесь окончания сохранения, потом перезапустите.")
            return
        self.upd_label.setText("Устанавливаю обновление…")
        self.upd_restart_btn.setEnabled(False)
        QApplication.processEvents()
        self._save_state()
        self.video.shutdown()
        try:
            updater.restart()
        except Exception as e:  # noqa — например, файл занят антивирусом
            QMessageBox.warning(self, "Обновление", f"Не удалось установить обновление:\n{e}")
            os._exit(1)

    def _upd_later(self):
        self.upd_banner.hide()
        self.status.setText(f"Версия {self._upd_release.version} установится при закрытии "
                            f"программы.")

    def _upd_installed(self):
        self._stop_update_worker()
        self._upd_installing = False
        if FROZEN:
            self._upd_ready()       # скачано в фоне — показать полоску «Перезапустить»
            return
        QMessageBox.information(self, "Обновление", f"Версия {self._upd_release.version} "
                                                     f"установлена. Программа перезапустится.")
        self._save_state()
        self.video.shutdown()
        updater.restart()

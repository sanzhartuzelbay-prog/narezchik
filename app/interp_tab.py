"""
Вкладка «Плавность» (F7): интерполяция кадров RIFE — как во Flowframes, прямо в Lumon.
Очередь видео (файлы, отрезок из «Нарезки», план сценпака) → ×2/×3/×4 или до 60/120 к/с,
по желанию замедление. Сама работа — app/interp.py.
"""
import os
import subprocess
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFrame,
                               QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox,
                               QProgressBar, QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget)

from . import interp, theme
from .ffmpeg_tools import Cancelled, ToolError, format_time, probe
from .pages import pages

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".m2ts", ".wmv", ".flv", ".mpg")

MODES = [f"x{k}" for k in range(2, 11)] + ["fps60", "fps120"]
QUALITY = [(18, "Высокое"), (14, "Максимальное (файл больше)"), (23, "Компактное")]


class _Worker(QObject):
    progress = Signal(float)
    status = Signal(str)
    one_done = Signal(int, str)
    finished = Signal(list, str, str)       # готовые файлы, ошибка, подробности

    def __init__(self, kind, payload):
        super().__init__()
        self.kind, self.payload = kind, payload

    def run(self):
        done, err, details = [], "", ""
        try:
            if self.kind == "install":
                interp.install(self.payload, self.progress.emit, self.status.emit)
            elif self.kind == "install_trt":
                from . import interp_trt
                interp_trt.install(interp.CANCEL, self.progress.emit, self.status.emit)
            else:
                total = len(self.payload)
                for k, (row, job) in enumerate(self.payload):
                    pre = f"[{k + 1}/{total}] " if total > 1 else ""
                    path = interp.run(job, lambda p, k=k: self.progress.emit((k + p) / total),
                                      lambda s, pre=pre: self.status.emit(pre + s))
                    done.append(path)
                    self.one_done.emit(row, path)
        except Cancelled:
            err = "Отменено"
        except ToolError as e:
            err, details = str(e), e.details
        except Exception as e:   # noqa
            import traceback
            err, details = f"Неожиданная ошибка: {e}", traceback.format_exc()
        finally:
            if self.kind == "jobs":
                from . import interp_trt
                interp_trt.shutdown()       # отпустить видеокарту после очереди
        self.finished.emit(done, err, details)


class _DropList(QListWidget):
    dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.ExtendedSelection)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        self.dropped.emit(files)
        e.acceptProposedAction()


def _card(title):
    f = QFrame()
    theme.mark(f, role="card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(14, 10, 14, 12)
    lay.setSpacing(8)
    if title:
        t = QLabel(title)
        theme.mark(t, role="title")
        lay.addWidget(t)
    return f, lay


class InterpPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.st = main.settings
        self.thread = None
        self.worker = None
        self.last_out = ""
        self._tray = None
        self._build()
        self._refresh_rife()

    # ------------------------------------------------------------ интерфейс
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 6, 12, 10)
        root.setSpacing(10)
        head = QLabel("Плавность — нейросеть дорисовывает кадры между настоящими (RIFE, как во Flowframes)")
        theme.mark(head, role="title")
        root.addWidget(head)

        cols = QHBoxLayout()
        cols.setSpacing(10)
        root.addLayout(cols, 1)

        # --- очередь
        qcard, ql = _card("Видео")
        self.list = _DropList()
        self.list.dropped.connect(self.add_files)
        ql.addWidget(self.list, 1)
        hint = QLabel("Перетащите видео сюда или добавьте кнопками. Можно сразу несколько — сделаются по очереди.")
        hint.setWordWrap(True)
        theme.mark(hint, role="hint")
        ql.addWidget(hint)
        row = QHBoxLayout()
        for text, slot, tip in (
                ("+ Файлы…", self.choose_files, "Выбрать видео на диске"),
                ("✂ Отрезок из «Нарезки»", self.add_range,
                 "Отрезок между «Начало» и «Конец» открытого фильма (без отрезка — весь фильм)"),
                ("🎞 План сценпака", self.add_shot, "Выбранный план в списке сценпака"),
                ("Убрать", self.remove_selected, ""), ("Очистить", self.clear_list, "")):
            b = QPushButton(text)
            b.clicked.connect(lambda *_, s=slot: s())
            if tip:
                b.setToolTip(tip)
            row.addWidget(b)
        row.addStretch(1)
        ql.addLayout(row)
        cols.addWidget(qcard, 3)

        # --- настройки
        side = QVBoxLayout()
        side.setSpacing(10)
        cols.addLayout(side, 2)

        rcard, rl = _card("Нейросеть")
        self.engine = QComboBox()
        self.engine.addItem("Vulkan — работает сразу", "vulkan")
        self.engine.addItem("TensorRT (NVIDIA) — в 3–5 раз быстрее", "trt")
        self.engine.setToolTip("TensorRT считает на тензорных ядрах RTX и держит кадры в памяти.\n"
                               "Один раз нужно скачать ~4 ГБ (PyTorch, CUDA, TensorRT), модель RIFE 4.26.")
        self._restore_combo(self.engine, "interp/engine", "vulkan")
        self.engine.currentIndexChanged.connect(self._refresh_rife)
        rl.addWidget(self.engine)
        self.model = QComboBox()
        for key, name in interp.MODELS:
            self.model.addItem(name, key)
        self._restore_combo(self.model, "interp/model", interp.DEFAULT_MODEL)
        self.model.currentIndexChanged.connect(self._refresh_rife)
        rl.addWidget(self.model)
        self.rife_state = QLabel()
        self.rife_state.setWordWrap(True)
        rl.addWidget(self.rife_state)
        self.install_btn = QPushButton("⬇ Скачать RIFE (~15 МБ)")
        self.install_btn.clicked.connect(self.install)
        rl.addWidget(self.install_btn)
        side.addWidget(rcard)

        scard, sl = _card("Настройки")
        sl.addWidget(QLabel("Сколько кадров:"))
        self.mode = QComboBox()
        for key in MODES:
            self.mode.addItem(key, key)
        self.src_fps = None
        self._label_modes()
        self._restore_combo(self.mode, "interp/mode", "x2")
        sl.addWidget(self.mode)
        self.slowmo = QCheckBox("Замедление вместо плавности (slow-mo, без звука)")
        self.slowmo.setToolTip("FPS остаётся как у исходника, а видео становится в 2–4 раза медленнее")
        self.slowmo.setChecked(self.st.value("interp/slowmo", False, type=bool))
        sl.addWidget(self.slowmo)
        self.scenes = QCheckBox("Не смешивать кадры на склейках сцен")
        self.scenes.setToolTip("На месте монтажной склейки повторяется настоящий кадр, без «месива» двух сцен")
        self.scenes.setChecked(self.st.value("interp/scenes", True, type=bool))
        sl.addWidget(self.scenes)
        sl.addWidget(QLabel("Качество видео:"))
        self.quality = QComboBox()
        for q, name in QUALITY:
            self.quality.addItem(name, q)
        self._restore_combo(self.quality, "interp/quality", 18)
        sl.addWidget(self.quality)
        orow = QHBoxLayout()
        self.out_label = QLabel()
        self.out_label.setWordWrap(True)
        theme.mark(self.out_label, role="hint")
        orow.addWidget(self.out_label, 1)
        b = QPushButton("Папка…")
        b.clicked.connect(self.choose_out)
        orow.addWidget(b)
        b2 = QPushButton("Рядом с видео")
        b2.clicked.connect(lambda: self._set_out(""))
        orow.addWidget(b2)
        sl.addLayout(orow)
        self._set_out(self.st.value("interp/out_dir", "") or "")
        side.addWidget(scard)
        side.addStretch(1)

        # --- запуск
        brow = QHBoxLayout()
        self.go_btn = QPushButton("▶ Сделать плавным")
        theme.mark(self.go_btn, kind="primary")
        self.go_btn.clicked.connect(self.start)
        brow.addWidget(self.go_btn)
        self.cancel_btn = QPushButton("Отмена")
        self.cancel_btn.clicked.connect(lambda: interp.CANCEL.set())
        self.cancel_btn.hide()
        brow.addWidget(self.cancel_btn)
        self.open_btn = QPushButton("📂 Показать файл")
        self.open_btn.clicked.connect(self.show_result)
        self.open_btn.hide()
        brow.addWidget(self.open_btn)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(8)
        brow.addWidget(self.bar, 1)
        root.addLayout(brow)
        self.status = QLabel("")
        theme.mark(self.status, role="muted")
        root.addWidget(self.status)

    def _restore_combo(self, combo, key, default):
        val = self.st.value(key, default)
        for i in range(combo.count()):
            if str(combo.itemData(i)) == str(val):
                combo.setCurrentIndex(i)
                return

    def _save(self):
        self.st.setValue("interp/model", self.model.currentData())
        self.st.setValue("interp/engine", self.engine.currentData())
        self.st.setValue("interp/mode", self.mode.currentData())
        self.st.setValue("interp/slowmo", self.slowmo.isChecked())
        self.st.setValue("interp/scenes", self.scenes.isChecked())
        self.st.setValue("interp/quality", self.quality.currentData())
        self.st.setValue("interp/out_dir", self.out_dir)

    def _label_modes(self):
        """Подписи «2x → 48 к/с»: итоговый FPS по первому видео в списке (без видео — по 24 к/с)."""
        fps = None
        for row in range(self.list.count()) if hasattr(self, "list") else ():
            fps = self.list.item(row).data(Qt.UserRole).get("fps")
            if fps:
                break
        base = fps or 24.0
        src = f"{base:.3g}" if fps else "24"
        for i in range(self.mode.count()):
            key = self.mode.itemData(i)
            if key.startswith("fps"):
                text = f"До {key[3:]} к/с"
            else:
                k = int(key[1:])
                text = f"{k}x  →  {base * k:.4g} к/с"
            self.mode.setItemText(i, text)
        self.mode.setToolTip(f"Итоговый FPS посчитан для {src} к/с"
                             + ("" if fps else " (добавьте видео — посчитаю по нему)"))

    def _set_out(self, d):
        self.out_dir = d
        self.out_label.setText(f"Сохранять в: {d}" if d else "Сохранять рядом с исходным видео")

    def choose_out(self):
        d = QFileDialog.getExistingDirectory(self, "Куда сохранять плавные видео", self.out_dir or "")
        if d:
            self._set_out(d)
            self._save()

    def _trt(self):
        return self.engine.currentData() == "trt"

    def _ready(self):
        if self._trt():
            from . import interp_trt
            return interp_trt.installed()
        return interp.installed(self.model.currentData())

    def _refresh_rife(self):
        m = self.model.currentData()
        self.model.setEnabled(not self._trt())
        if self._trt():
            from . import interp_trt
            self.model.setToolTip("В режиме TensorRT всегда RIFE 4.26")
            if interp_trt.installed():
                self.rife_state.setText("✅ TensorRT готов (RIFE 4.26). Первый запуск под новое "
                                        "разрешение готовит движок несколько минут.")
                self.install_btn.hide()
            else:
                ok = interp_trt.is_nvidia()
                self.rife_state.setText("Один раз скачать ~4 ГБ (займёт ~7 ГБ на диске C:)." if ok else
                                        "⚠ Видеокарта NVIDIA не найдена — TensorRT не заработает.")
                self.install_btn.setText("⬇ Установить TensorRT (~4 ГБ)")
                self.install_btn.show()
            return
        self.model.setToolTip("")
        self.install_btn.setText("⬇ Скачать RIFE (~15 МБ)")
        if interp.installed(m):
            self.rife_state.setText("✅ Готово к работе (видеокарта через Vulkan)")
            self.install_btn.hide()
        else:
            what = "программа и модель" if interp.exe_path() is None else "эта модель"
            self.rife_state.setText(f"Нужно скачать один раз: {what} с GitHub.")
            self.install_btn.show()

    # ------------------------------------------------------------ очередь
    def _add(self, src, start=None, end=None, label=""):
        name = Path(src).name
        text = name
        if start is not None:
            text += f"   ✂ {format_time(start)} – {format_time(end)}"
        if label:
            text += f"   «{label}»"
        it = QListWidgetItem(text)
        try:
            fps = probe(src).fps
        except Exception:
            fps = None
        it.setData(Qt.UserRole, {"src": src, "start": start, "end": end, "label": label, "fps": fps})
        it.setToolTip(src)
        self.list.addItem(it)
        self._label_modes()

    def add_files(self, files):
        for f in files:
            p = Path(f)
            if p.is_dir():
                for x in sorted(p.iterdir()):
                    if x.suffix.lower() in VIDEO_EXT:
                        self._add(str(x))
            elif p.suffix.lower() in VIDEO_EXT:
                self._add(str(p))

    def choose_files(self):
        exts = " ".join("*" + e for e in VIDEO_EXT)
        files, _ = QFileDialog.getOpenFileNames(self, "Видео для плавности",
                                                self.st.value("interp/last_dir", "") or "",
                                                f"Видео ({exts});;Все файлы (*)")
        if files:
            self.st.setValue("interp/last_dir", str(Path(files[0]).parent))
            self.add_files(files)

    def _film(self):
        info = getattr(self.main, "info", None)
        if not info:
            QMessageBox.information(self, "Плавность", "Сначала откройте фильм во вкладке «Нарезка».")
            return None
        return info

    def add_range(self):
        info = self._film()
        if not info:
            return
        m = self.main
        if m.in_t is None and m.out_t is None:
            if QMessageBox.question(self, "Плавность",
                                    "Отрезок не выбран. Сделать плавным весь фильм? Это может быть очень долго."
                                    ) != QMessageBox.Yes:
                return
            self._add(str(info.path))
            return
        a, b = m._range_seconds()
        self._add(str(info.path), a, b + 1 / info.fps)

    def add_shot(self):
        info = self._film()
        if not info:
            return
        try:
            shot = self.main._selected_shot()
        except Exception:
            shot = None
        if not shot:
            QMessageBox.information(self, "Плавность", "Выберите план в списке сценпака.")
            return
        g = (lambda k: shot.get(k)) if isinstance(shot, dict) else (lambda k: getattr(shot, k, None))
        self._add(str(info.path), float(g("start")), float(g("end")), g("name") or "")

    def remove_selected(self):
        for it in self.list.selectedItems():
            self.list.takeItem(self.list.row(it))
        self._label_modes()

    def clear_list(self):
        self.list.clear()
        self._label_modes()

    # ------------------------------------------------------------ работа
    def _busy(self, on):
        self.go_btn.setEnabled(not on)
        self.install_btn.setEnabled(not on)
        self.cancel_btn.setVisible(on)
        if on:
            self.open_btn.hide()
            self.bar.setValue(0)

    def _run(self, kind, payload):
        interp.CANCEL.clear()
        self._busy(True)
        self.thread = QThread(self)
        self.worker = _Worker(kind, payload)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(lambda p: self.bar.setValue(int(p * 1000)))
        self.worker.status.connect(self.status.setText)
        self.worker.one_done.connect(self._one_done)
        self.worker.finished.connect(lambda d, e, x, k=kind: self._finished(k, d, e, x))
        self.thread.start()

    def install(self):
        self._save()
        if self._trt():
            if QMessageBox.question(self, "Плавность",
                                    "Скачать TensorRT для видеокарты NVIDIA?\n\n"
                                    "Будет загружено около 4 ГБ (Python, PyTorch с CUDA, TensorRT, "
                                    "модель RIFE 4.26), на диске C: займёт около 7 ГБ. "
                                    "Это делается один раз.") != QMessageBox.Yes:
                return
            self._run("install_trt", None)
            return
        self._run("install", [self.model.currentData()])

    def start(self):
        if self.thread is not None:
            return
        m = self.model.currentData()
        if not self._ready():
            self.install()
            return
        if self.list.count() == 0:
            QMessageBox.information(self, "Плавность", "Добавьте видео в список.")
            return
        self._save()
        mode = self.mode.currentData()
        jobs = []
        for row in range(self.list.count()):
            it = self.list.item(row)
            d = it.data(Qt.UserRole)
            if d.get("done"):
                continue
            job = interp.Job(src=d["src"], start=d["start"], end=d["end"],
                             mode="fps" if mode.startswith("fps") else mode,
                             target_fps=float(mode[3:]) if mode.startswith("fps") else 60.0,
                             slowmo=self.slowmo.isChecked(), model=m,
                             scene_detect=self.scenes.isChecked(),
                             quality=int(self.quality.currentData()),
                             engine=self.engine.currentData())
            out = Path(interp.default_out(job))
            if d.get("label"):
                out = out.with_name(f"{_safe(d['label'])} [{job.tag()} RIFE].mp4")
            if self.out_dir:
                out = Path(self.out_dir) / out.name
            job.out_path = str(_free_name(out))
            jobs.append((row, job))
        if not jobs:
            self.status.setText("Всё в списке уже сделано. «Очистить» — и добавьте новые видео.")
            return
        self._run("jobs", jobs)

    def _one_done(self, row, path):
        it = self.list.item(row)
        if it is not None:
            d = dict(it.data(Qt.UserRole))
            d["done"] = path
            it.setData(Qt.UserRole, d)
            it.setText("✅ " + it.text())
        self.last_out = path

    def _finished(self, kind, done, err, details):
        self.thread.quit()
        self.thread.wait()
        self.thread = self.worker = None
        self._busy(False)
        self._refresh_rife()
        if kind in ("install", "install_trt"):
            if err:
                self._fail(err, details)
            else:
                self.status.setText("✅ TensorRT установлен. Можно делать плавным." if kind == "install_trt"
                                    else "✅ RIFE скачан. Можно делать плавным.")
                if kind == "install_trt":
                    self._notify("TensorRT установлен")
            return
        if done:
            self.open_btn.show()
        if err:
            self._fail(err, details)
            return
        self.bar.setValue(1000)
        msg = f"✅ Готово: {Path(done[-1]).name}" if len(done) == 1 else f"✅ Готово видео: {len(done)}"
        self.status.setText(msg)
        self._notify(msg)

    def _fail(self, err, details):
        if err == "Отменено":
            self.status.setText("⏹ Отменено.")
            return
        self.status.setText(f"❌ {err}")
        box = QMessageBox(QMessageBox.Warning, "Плавность", err, parent=self)
        if details:
            box.setDetailedText(details)
        box.exec()

    def _notify(self, msg):
        QApplication.alert(self.main)
        if self.main.isActiveWindow() or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray is None:
            self._tray = QSystemTrayIcon(self.main.windowIcon(), self)
        self._tray.show()
        self._tray.showMessage("Lumon — плавность", msg, QSystemTrayIcon.Information, 6000)

    def show_result(self):
        if self.last_out and os.path.exists(self.last_out):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.last_out)])

    def closeEvent(self, e):
        if self.thread is not None:
            interp.CANCEL.set()
            self.thread.quit()
            self.thread.wait(5000)
        super().closeEvent(e)


def _safe(name):
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip() or "план"


def _free_name(p: Path) -> Path:
    if not p.exists():
        return p
    for i in range(2, 1000):
        q = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not q.exists():
            return q
    return p


def setup(main):
    """Вкладка «Плавность» (F7) рядом с «Нарезкой»."""
    pg = pages(main)
    pg.add("interp", "Плавность", lambda: InterpPage(main), order=10,
           tip="Интерполяция кадров нейросетью RIFE: больше FPS и плавное замедление (F7)")
    act = QAction("Плавность", main)
    act.setShortcut("F7")
    act.triggered.connect(lambda *_: pg.show("interp"))
    main.addAction(act)
    return pg

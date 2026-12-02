"""Точка входа: запускает окно программы."""
import os
import sys
import traceback
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))   # запущен установленный Нарезчик.exe
if FROZEN:
    # папка программы может быть недоступна для записи — лог кладём в %APPDATA%\Нарезчик
    LOG = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "cutter.log"
    ICON = Path(sys._MEIPASS) / "icon.ico"
else:
    LOG = Path(__file__).resolve().parent / "cutter.log"
    ICON = Path(__file__).resolve().parent / "packaging" / "icon.ico"


def _show_fatal(text):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(text, encoding="utf-8")
    except OSError:
        pass
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance() or QApplication(sys.argv)
        box = QMessageBox(QMessageBox.Critical, "Нарезчик — ошибка",
                          text.strip().splitlines()[-1][:500])
        box.setDetailedText(text)
        box.exec()
    except Exception:
        print(text)


def _dark_theme(app):
    """Тёмная тема в духе After Effects."""
    from PySide6.QtGui import QColor, QPalette
    app.setStyle("Fusion")
    pal = QPalette()
    colors = {
        QPalette.Window: "#232323", QPalette.WindowText: "#d2d2d2",
        QPalette.Base: "#1b1b1b", QPalette.AlternateBase: "#262626",
        QPalette.ToolTipBase: "#2e2e2e", QPalette.ToolTipText: "#e0e0e0",
        QPalette.Text: "#d2d2d2", QPalette.Button: "#333333",
        QPalette.ButtonText: "#d8d8d8", QPalette.BrightText: "#ff5555",
        QPalette.Highlight: "#2f6fd8", QPalette.HighlightedText: "#ffffff",
        QPalette.Link: "#5aa0ff", QPalette.PlaceholderText: "#777777",
    }
    for role, c in colors.items():
        pal.setColor(role, QColor(c))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, QColor("#6a6a6a"))
    app.setPalette(pal)


def _excepthook(etype, value, tb):
    _show_fatal("".join(traceback.format_exception(etype, value, tb)))


def _load_plugins(window):
    """
    Личные дополнения: файлы *.py из %APPDATA%\\Нарезчик\\plugins, в каждом функция
    setup(window). У обычных пользователей этой папки нет — программа работает как обычно.
    """
    folder = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "plugins"
    if not folder.is_dir():
        return
    import importlib.util
    for f in sorted(folder.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"narezchik_plugin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.setup(window)
        except Exception:
            try:   # сломанный плагин не должен мешать программе
                with open(LOG, "a", encoding="utf-8") as log:
                    log.write(f"Плагин {f.name}:\n{traceback.format_exc()}\n")
            except OSError:
                pass


def main():
    sys.excepthook = _excepthook
    try:   # скачанное в прошлый раз обновление, которое не успело поставиться
        from app import updater
        updater.apply_pending_at_start()
    except Exception:
        pass
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    if sys.platform == "win32":
        # своя группа на панели задач — там будет иконка Нарезчика, а не Python
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Narezchik.Cutter")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName("Нарезчик")
    app.setOrganizationName("Cutter")
    if ICON.exists():
        app.setWindowIcon(QIcon(str(ICON)))
    try:
        from app import config
        if config.DARK_THEME:
            _dark_theme(app)
        from app.main_window import MainWindow
        window = MainWindow()
    except Exception:
        _show_fatal(traceback.format_exc())
        return 1
    _load_plugins(window)
    window.show()
    # Файл можно передать аргументом или перетащить на run.bat;
    # без аргумента открывается фильм, с которым работали в прошлый раз
    if len(sys.argv) > 1:
        window.open_file(sys.argv[1])
    else:
        last = window.settings.value("last_file", "") or ""
        if last and Path(last).is_file():
            window.open_file(last)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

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
        box = QMessageBox(QMessageBox.Critical, "Lumon — ошибка",
                          text.strip().splitlines()[-1][:500])
        box.setDetailedText(text)
        box.exec()
    except Exception:
        print(text)


def _dark_theme(app):
    """Единая тёмная тема Нарезчика (цвета, шрифты, кнопки) — см. app/theme.py."""
    from app import theme
    theme.apply(app)


def _migrate_shortcuts():
    """
    Программа переименована в Lumon. Обновление заплаткой не трогает ярлыки, поэтому один раз
    переименовываем «Нарезчик.lnk» в «Пуске» и на рабочем столе и обновляем кэш иконок Windows.
    """
    if not FROZEN or sys.platform != "win32":
        return
    flag = LOG.parent / "lumon_shortcuts.done"
    if flag.exists():
        return
    import subprocess
    home = Path(os.environ.get("USERPROFILE", Path.home()))
    folders = [Path(os.environ.get("APPDATA", home)) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
               home / "Desktop", home / "OneDrive" / "Desktop", home / "OneDrive" / "Рабочий стол"]
    for d in folders:
        old, new = d / "Нарезчик.lnk", d / "Lumon.lnk"
        try:
            if old.exists() and not new.exists():
                old.rename(new)
        except OSError:
            pass
    # явно прописываем иконку в ярлыки — иначе Windows показывает старую из кэша
    ps = ("$s=New-Object -ComObject WScript.Shell;$e='" + sys.executable.replace("'", "''") + "';"
          + "".join("if(Test-Path '{0}'){{$l=$s.CreateShortcut('{0}');$l.IconLocation=$e+',0';$l.Save()}};"
                    .format(str(d / "Lumon.lnk").replace("'", "''")) for d in folders)
          + "ie4uinit.exe -show")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         creationflags=0x08000000)
    except OSError:
        pass
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("ok", encoding="utf-8")
    except OSError:
        pass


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
        if config.DARK_THEME:
            from app import theme
            theme.polish(window)
    except Exception:
        _show_fatal(traceback.format_exc())
        return 1
    try:   # вкладка «Плавность» (F7): интерполяция кадров RIFE
        from app import interp_tab
        interp_tab.setup(window)
    except Exception:
        try:
            with open(LOG, "a", encoding="utf-8") as log:
                log.write("Плавность:\n" + traceback.format_exc() + "\n")
        except OSError:
            pass
    try:   # вкладка «Чат» (F12): узел p2p-сети, голос, демонстрация экрана
        from app import chat_tab
        chat_tab.setup(window)
    except Exception:
        try:
            with open(LOG, "a", encoding="utf-8") as log:
                log.write("Чат:\n" + traceback.format_exc() + "\n")
        except OSError:
            pass
    try:
        _migrate_shortcuts()
    except Exception:
        pass
    _load_plugins(window)
    window.show()
    # Файл можно передать аргументом или перетащить на run.bat;
    # без аргумента открывается фильм, с которым работали в прошлый раз
    pg = getattr(window, "_claude_pages", None)
    if pg is not None and "main" in pg.locked:   # нарезка закрыта — фильмы не открываем
        pass
    elif len(sys.argv) > 1:
        window.open_file(sys.argv[1])
    else:
        last = window.settings.value("last_file", "") or ""
        if last and Path(last).is_file():
            window.open_file(last)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

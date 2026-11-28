"""
АВТООБНОВЛЕНИЕ через GitHub Releases.

Как это работает:
  1. При запуске программа спрашивает у GitHub последний релиз репозитория
     config.UPDATE_REPO (например "username/narezchik").
  2. Если его номер (тег вида v1.2.0) больше, чем в файле VERSION, — предлагает обновиться.
  3. Установленная программа (Narezchik.exe) тихо скачивает обновление в фоне:
       • заплатку Narezchik-patch-<старая>-to-<новая>.zip (только изменённые файлы,
         обычно 2–4 МБ), если она есть для текущей версии, — файлы подменяются за секунду;
       • иначе полный установщик Narezchik-Setup-<версия>.exe — он ставится тихо.
     Применяется по кнопке «Перезапустить» или при закрытии программы.
     Настройки и сценпаки сохраняются.
  4. Запуск из исходников (run.bat) — скачивает исходники релиза, заменяет файлы
     программы (папки .venv и bin, настройки и логи не трогает) и перезапускает run.bat.

Как выпустить обновление — см. README.md, раздел «Выпуск обновления».
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import config
from .ffmpeg_tools import APP_DIR, FROZEN

VERSION_FILE = APP_DIR / "VERSION"

# Что НЕ трогаем при обновлении
KEEP = {".venv", "bin", ".git", "cutter.log", "VERSION.local"}


def current_version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"


def _parse(v: str):
    v = v.strip().lstrip("vV")
    parts = []
    for p in v.split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts + [0] * (3 - len(parts)))


def is_newer(remote: str, local: str) -> bool:
    return _parse(remote) > _parse(local)


@dataclass
class Release:
    version: str        # "1.2.0"
    notes: str          # что нового (текст релиза)
    zip_url: str        # исходники (для запуска через run.bat)
    setup_url: str = ""  # установщик .exe (для установленной программы)
    setup_name: str = ""
    patch_url: str = ""  # заплатка с текущей версии (только изменённые файлы)
    patch_size: int = 0
    setup_size: int = 0


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "narezchik-updater",
                                               "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)


def check_for_update() -> Release | None:
    """Вернёт Release, если есть версия новее текущей, иначе None. Бросает исключение при ошибке сети."""
    repo = (config.UPDATE_REPO or "").strip()
    if not repo:
        return None
    with _get(f"https://api.github.com/repos/{repo}/releases/latest") as r:
        data = json.load(r)
    tag = data.get("tag_name") or ""
    if not tag or not is_newer(tag, current_version()):
        return None
    # Если к релизу приложен архив .zip — берём его, иначе исходники тега
    url = data.get("zipball_url")
    rel = Release(version=tag.lstrip("vV"), notes=(data.get("body") or "").strip(), zip_url=url)
    patch_name = f"narezchik-patch-{current_version()}-to-{rel.version}.zip"
    for a in data.get("assets", []):
        name = a.get("name", "")
        low = name.lower()
        if low == patch_name:
            rel.patch_url, rel.patch_size = a["browser_download_url"], int(a.get("size") or 0)
        elif low.startswith("narezchik-patch-") or low == "manifest.json":
            continue
        elif low.endswith(".zip"):
            rel.zip_url = a["browser_download_url"]
        elif low.endswith(".exe") and "setup" in low:
            rel.setup_url, rel.setup_name = a["browser_download_url"], name
            rel.setup_size = int(a.get("size") or 0)
    if FROZEN and not (rel.setup_url or rel.patch_url):
        return None      # к релизу ещё не приложен установщик — обновлять нечем
    return rel


STOP = threading.Event()     # программу закрывают — прекратить скачивание


def _download(url, dest: Path, on_progress=None):
    tmp = dest.with_suffix(dest.suffix + ".part")
    with _get(url, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            if STOP.is_set():
                raise RuntimeError("Скачивание прервано")
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if on_progress and total:
                on_progress(done / total)
    if total and done != total:
        raise RuntimeError("Обновление скачалось не полностью — попробуйте ещё раз")
    tmp.replace(dest)


_PENDING_SETUP = None   # скачанный установщик, который запустит restart()
_PENDING_PATCH = None   # скачанная заплатка, которую применит restart() / apply_on_exit()
UNINSTALL_KEY = (r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
                 r"\{A0388673-746E-4E00-9A14-861F5586C30E}_is1")


def _data_dir() -> Path:
    d = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log(msg: str):
    """Журнал обновлений: %APPDATA%\\Нарезчик\\update.log (чтобы было видно, что случилось)."""
    try:
        import datetime
        f = _data_dir() / "update.log"
        if f.exists() and f.stat().st_size > 200_000:
            f.write_text("", encoding="utf-8")
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  v{current_version()}  {msg}\n")
    except OSError:
        pass


def _pending_file() -> Path:
    return _data_dir() / "pending_update.json"


def _save_pending(kind: str, path: Path, to: str):
    """Запомнить скачанное обновление на диске — если программу закроют «не крестиком»
    (выключение ПК, «Снять задачу»), оно поставится при следующем запуске."""
    try:
        _pending_file().write_text(json.dumps({
            "kind": kind, "path": str(path), "dir": str(install_dir()),
            "from": current_version(), "to": to}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _clear_pending():
    try:
        _pending_file().unlink()
    except OSError:
        pass


def _relaunch(args=()):
    """
    Запустить программу заново и выйти. PYINSTALLER_RESET_ENVIRONMENT — иначе новый процесс
    наследует служебные переменные PyInstaller, считает себя «дочерним» и сразу закрывается.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    subprocess.Popen([sys.executable, *args], cwd=str(install_dir()), env=env,
                     creationflags=0x00000008)  # DETACHED_PROCESS
    os._exit(0)


def apply_pending_at_start():
    """
    Вызывается в самом начале запуска (до окна): если в прошлый раз обновление скачалось,
    но не поставилось — ставим сейчас и перезапускаемся (пара секунд).
    """
    if not FROZEN:
        return
    f = _pending_file()
    if not f.exists():
        return
    try:
        info = json.loads(f.read_text(encoding="utf-8"))
        path = Path(info["path"])
        ok = (info.get("dir") == str(install_dir()) and info.get("from") == current_version()
              and path.exists())
    except (OSError, ValueError, KeyError):
        ok = False
    if not ok:
        _clear_pending()
        return
    _clear_pending()      # одна попытка — если упадёт, не зацикливаемся
    if info["kind"] == "patch":
        try:
            _apply_patch(path)
        except Exception as e:  # noqa
            log(f"при запуске заплатка не применилась: {e}")
            return
        log(f"при запуске установлено {info.get('to')}")
        _relaunch(sys.argv[1:])
    else:
        log(f"при запуске запускаю установщик {info.get('to')}")
        subprocess.Popen([str(path), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/relaunch=1"],
                         creationflags=0x00000008)
        os._exit(0)


def install_dir() -> Path:
    """Папка установленной программы (где лежит Narezchik.exe)."""
    return Path(sys.executable).resolve().parent


def _writable(folder: Path) -> bool:
    try:
        probe = folder / ".narezchik_write_test"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def pending() -> bool:
    return bool(_PENDING_PATCH or _PENDING_SETUP)


def update_size(release: Release) -> int:
    """Сколько байт придётся скачать (для подписи «скачиваю 3 МБ»)."""
    if release.patch_url and _writable(install_dir()):
        return release.patch_size
    return release.setup_size


def cleanup_old():
    """Удалить файлы, оставшиеся от прошлой заплатки (*.old_upd). Вызывается при запуске."""
    if not FROZEN:
        return
    for p in install_dir().rglob("*.old_upd*"):
        try:
            p.unlink()
        except OSError:
            pass


def _apply_patch(zip_path: Path, root: Path = None):
    """
    Подменить файлы программы из заплатки. Работающий exe и загруженные DLL в Windows
    можно ПЕРЕИМЕНОВАТЬ (но не перезаписать): старые файлы уходят в *.old_upd,
    новые кладутся на их место. При ошибке всё возвращается как было.
    """
    root = (root or install_dir()).resolve()
    done = []   # [(новый файл или None, старый файл или None)]

    def stash(target: Path):
        old = target.with_name(target.name + ".old_upd")
        n = 1
        while old.exists():
            try:
                old.unlink()
                break
            except OSError:      # занят с прошлого раза — берём другое имя
                old = target.with_name(f"{target.name}.old_upd{n}")
                n += 1
        target.rename(old)
        return old

    with zipfile.ZipFile(zip_path) as z:
        info = json.loads(z.read("patch.json").decode("utf-8"))
        try:
            for name in z.namelist():
                if name == "patch.json" or name.endswith("/"):
                    continue
                target = (root / name).resolve()
                if root not in target.parents or target.is_dir():
                    raise RuntimeError(f"Неверный путь в заплатке: {name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                old = stash(target) if target.exists() else None
                done.append((target, old))
                with z.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            for name in info.get("removed", []):
                target = (root / name).resolve()
                if root in target.parents and target.is_file():
                    done.append((None, stash(target)))
        except BaseException:
            for target, old in reversed(done):      # откат
                try:
                    if target is not None and target.exists():
                        target.unlink()
                    if old is not None:
                        old.rename(old.with_name(old.name.split(".old_upd")[0]))
                except OSError:
                    pass
            raise
    _set_installed_version(info.get("to", ""))


def _set_installed_version(version: str):
    """Обновить номер версии в «Параметры → Приложения»."""
    if not version or sys.platform != "win32" or not FROZEN:
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, version)
    except OSError:
        pass


def apply_on_exit():
    """Программу закрывают, а обновление уже скачано — установить его без перезапуска."""
    global _PENDING_PATCH, _PENDING_SETUP
    if _PENDING_PATCH:
        try:
            _apply_patch(_PENDING_PATCH)
            _clear_pending()
            log("установлено при закрытии")
        except Exception as e:  # noqa — останется в pending_update.json, поставится при запуске
            log(f"при закрытии не установилось: {e}")
        _PENDING_PATCH = None
    elif _PENDING_SETUP:
        _clear_pending()
        log("при закрытии запускаю установщик")
        subprocess.Popen([str(_PENDING_SETUP), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                         creationflags=0x00000008)
        _PENDING_SETUP = None


def _find_root(extracted: Path) -> Path:
    """Папка внутри архива, где лежит main.py."""
    for p in [extracted, *extracted.rglob("*")]:
        if p.is_dir() and (p / "main.py").exists() and (p / "app").is_dir():
            return p
    raise RuntimeError("В архиве обновления не найден main.py")


def apply_update(release: Release, on_progress=None):
    """Скачать и установить обновление поверх текущей папки программы."""
    global _PENDING_SETUP, _PENDING_PATCH
    if FROZEN:
        # только скачиваем (в фоне); ставится в restart() или apply_on_exit()
        folder = Path(tempfile.gettempdir()) / "Narezchik-update"
        folder.mkdir(exist_ok=True)
        for old in list(folder.glob("*.exe")) + list(folder.glob("*.zip")):
            try:
                old.unlink()
            except OSError:
                pass
        if release.patch_url and _writable(install_dir()):
            dest = folder / f"patch-{release.version}.zip"
            _download(release.patch_url, dest, on_progress)
            with zipfile.ZipFile(dest) as z:       # заплатка целая и та самая?
                if z.testzip() is not None:
                    raise RuntimeError("Заплатка повреждена — попробуйте ещё раз")
                info = json.loads(z.read("patch.json").decode("utf-8"))
            if info.get("from") != current_version() or info.get("to") != release.version:
                raise RuntimeError("Заплатка не подходит к этой версии")
            _PENDING_PATCH = dest
            _save_pending("patch", dest, release.version)
            log(f"скачана заплатка до {release.version} ({dest.stat().st_size} байт)")
            return
        if not release.setup_url:
            raise RuntimeError("В релизе нет установщика")
        dest = folder / (release.setup_name or f"Narezchik-Setup-{release.version}.exe")
        _download(release.setup_url, dest, on_progress)
        _PENDING_SETUP = dest
        _save_pending("setup", dest, release.version)
        log(f"скачан установщик {release.version}")
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        archive = tmp / "update.zip"
        with _get(release.zip_url, timeout=60) as r, open(archive, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if on_progress and total:
                    on_progress(done / total)
        with zipfile.ZipFile(archive) as z:
            z.extractall(tmp / "x")
        root = _find_root(tmp / "x")

        # Папку app заменяем целиком (чтобы удалённые файлы не оставались),
        # остальные файлы — по одному.
        for item in root.iterdir():
            if item.name in KEEP:
                continue
            target = APP_DIR / item.name
            if item.is_dir():
                old = APP_DIR / (item.name + ".old_update")
                if old.exists():
                    shutil.rmtree(old, ignore_errors=True)
                try:
                    if target.exists():
                        target.rename(old)
                    shutil.copytree(item, target)
                except OSError:
                    # папку не дали переименовать (занята) — просто копируем поверх
                    shutil.copytree(item, target, dirs_exist_ok=True)
                shutil.rmtree(old, ignore_errors=True)
            else:
                shutil.copy2(item, target)
        # Номер версии — из релиза (на случай, если VERSION в архиве забыли обновить)
        VERSION_FILE.write_text(release.version + "\n", encoding="utf-8")


def restart():
    """Перезапустить программу (через run.bat — он доустановит библиотеки, если нужно)."""
    if FROZEN and _PENDING_PATCH:
        _apply_patch(_PENDING_PATCH)        # секунда: подмена изменённых файлов
        _clear_pending()
        log("установлено с перезапуском")
        _relaunch()
    if FROZEN and _PENDING_SETUP:
        _clear_pending()
        # установщик тихо ставит новую версию поверх и сам откроет программу (/relaunch=1)
        subprocess.Popen([str(_PENDING_SETUP), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                          "/relaunch=1"], creationflags=0x00000008)  # DETACHED_PROCESS
        os._exit(0)
    if sys.platform == "win32":
        bat = APP_DIR / "run.bat"
        subprocess.Popen(["cmd", "/c", "start", "", str(bat)], cwd=str(APP_DIR),
                         creationflags=0x00000008)  # DETACHED_PROCESS
    else:
        subprocess.Popen([sys.executable, str(APP_DIR / "main.py")], cwd=str(APP_DIR),
                         start_new_session=True)
    os._exit(0)

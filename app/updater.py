"""
АВТООБНОВЛЕНИЕ через GitHub Releases.

Как это работает:
  1. При запуске программа спрашивает у GitHub последний релиз репозитория
     config.UPDATE_REPO (например "username/narezchik").
  2. Если его номер (тег вида v1.2.0) больше, чем в файле VERSION, — предлагает обновиться.
  3. Установленная программа (Narezchik.exe) скачивает приложенный к релизу установщик
     Narezchik-Setup-<версия>.exe, закрывается, установщик тихо ставит новую версию
     поверх старой и снова открывает программу. Настройки и сценпаки сохраняются.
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
    setup_url = setup_name = ""
    for a in data.get("assets", []):
        name = a.get("name", "")
        if name.lower().endswith(".zip"):
            url = a["browser_download_url"]
        elif name.lower().endswith(".exe") and "setup" in name.lower():
            setup_url, setup_name = a["browser_download_url"], name
    if FROZEN and not setup_url:
        return None      # к релизу ещё не приложен установщик — обновлять нечем
    return Release(version=tag.lstrip("vV"), notes=(data.get("body") or "").strip(),
                   zip_url=url, setup_url=setup_url, setup_name=setup_name)


def _download(url, dest: Path, on_progress=None):
    tmp = dest.with_suffix(dest.suffix + ".part")
    with _get(url, timeout=60) as r, open(tmp, "wb") as f:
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
    if total and done != total:
        raise RuntimeError("Обновление скачалось не полностью — попробуйте ещё раз")
    tmp.replace(dest)


_PENDING_SETUP = None   # скачанный установщик, который запустит restart()


def _find_root(extracted: Path) -> Path:
    """Папка внутри архива, где лежит main.py."""
    for p in [extracted, *extracted.rglob("*")]:
        if p.is_dir() and (p / "main.py").exists() and (p / "app").is_dir():
            return p
    raise RuntimeError("В архиве обновления не найден main.py")


def apply_update(release: Release, on_progress=None):
    """Скачать и установить обновление поверх текущей папки программы."""
    global _PENDING_SETUP
    if FROZEN:
        folder = Path(tempfile.gettempdir()) / "Narezchik-update"
        folder.mkdir(exist_ok=True)
        for old in folder.glob("*.exe"):
            try:
                old.unlink()
            except OSError:
                pass
        dest = folder / (release.setup_name or f"Narezchik-Setup-{release.version}.exe")
        _download(release.setup_url, dest, on_progress)
        _PENDING_SETUP = dest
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
    if FROZEN and _PENDING_SETUP:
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

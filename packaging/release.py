"""
ВЫПУСК НОВОЙ ВЕРСИИ (запускается из release.bat).
Собирает установщик и выкладывает его на GitHub как релиз v<VERSION>.
Установленные Нарезчики увидят обновление при следующем запуске.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def fail(msg):
    print("\nОшибка: " + msg)
    sys.exit(1)


def find_gh():
    gh = shutil.which("gh")
    if gh:
        return gh
    links = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "gh.exe"
    if links.exists():
        return str(links)
    fail("не найден GitHub CLI. Установите: winget install GitHub.cli")


def run(args, **kw):
    print("> " + " ".join(str(a) for a in args))
    return subprocess.run(args, cwd=ROOT, **kw)


def main():
    gh = find_gh()
    if subprocess.run([gh, "auth", "status"], capture_output=True).returncode != 0:
        fail("не выполнен вход в GitHub. Выполните: gh auth login")

    ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if subprocess.run([gh, "release", "view", f"v{ver}"], cwd=ROOT,
                      capture_output=True).returncode == 0:
        fail(f"версия {ver} уже выпущена. Увеличьте номер в файле VERSION.")
    print(f"Выпускаю версию {ver}")
    notes = os.environ.get("RELEASE_NOTES")
    if notes is None:
        try:
            notes = input("Что нового (одной строкой, можно пусто): ").strip()
        except EOFError:
            notes = ""
    notes = notes or "Исправления и улучшения."

    if run(["cmd", "/c", str(ROOT / "build.bat"), "quiet"], stdin=subprocess.DEVNULL).returncode:
        fail("сборка не удалась")
    setup = ROOT / "build" / "installer" / f"Narezchik-Setup-{ver}.exe"
    if not setup.exists():
        fail(f"не найден {setup}")

    run(["git", "add", "-A"], check=True)
    run(["git", "commit", "-q", "-m", f"Версия {ver}"])          # «нечего коммитить» — не ошибка
    if run(["git", "push", "-q"]).returncode:
        fail("не удалось отправить код на GitHub")
    if run([gh, "release", "create", f"v{ver}", str(setup), "--title", f"Нарезчик {ver}",
            "--notes", notes]).returncode:
        fail("не удалось создать релиз")
    print(f"\nГотово: версия {ver} выпущена. Программы обновятся при следующем запуске.")


if __name__ == "__main__":
    main()

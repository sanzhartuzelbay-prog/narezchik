"""
ВЫПУСК НОВОЙ ВЕРСИИ (запускается из release.bat).
Собирает установщик и выкладывает его на GitHub как релиз v<VERSION>.
Установленные Нарезчики увидят обновление при следующем запуске.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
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


def manifest(folder: Path) -> dict:
    """{путь: [sha256, размер]} всех файлов сборки — чтобы найти, что изменилось."""
    out = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            out[p.relative_to(folder).as_posix()] = [
                hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size]
    return out


def make_patch(gh, prev_tag, ver, dist: Path, new_mf: dict):
    """
    Заплатка с прошлой версии: zip только с изменёнными файлами (обычно 2–4 МБ).
    Программа прошлой версии скачает её вместо полного установщика.
    """
    if not prev_tag:
        return None
    tmp = Path(tempfile.mkdtemp())
    got = subprocess.run([gh, "release", "download", prev_tag, "-p", "manifest.json",
                          "-D", str(tmp)], cwd=ROOT, capture_output=True)
    if got.returncode or not (tmp / "manifest.json").exists():
        print(f"У {prev_tag} нет manifest.json — заплатки не будет, обновятся установщиком.")
        return None
    old_mf = json.loads((tmp / "manifest.json").read_text(encoding="utf-8"))
    changed = [k for k, v in new_mf.items() if old_mf.get(k, [None])[0] != v[0]]
    removed = [k for k in old_mf if k not in new_mf]
    size = sum(new_mf[k][1] for k in changed)
    if size > 80e6:
        print(f"Изменилось много ({size / 1e6:.0f} МБ) — заплатки не будет, только установщик.")
        return None
    prev_ver = prev_tag.lstrip("vV")
    path = ROOT / "build" / "installer" / f"narezchik-patch-{prev_ver}-to-{ver}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr("patch.json", json.dumps({"from": prev_ver, "to": ver, "removed": removed},
                                            ensure_ascii=False))
        for k in changed:
            z.write(dist / k, k)
    print(f"Заплатка {prev_ver} → {ver}: {len(changed)} файлов, "
          f"{path.stat().st_size / 1e6:.1f} МБ (вместо полного установщика)")
    return path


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
    dist = ROOT / "build" / "dist" / "Narezchik"
    new_mf = manifest(dist)
    mf_path = ROOT / "build" / "installer" / "manifest.json"
    mf_path.write_text(json.dumps(new_mf, indent=0), encoding="utf-8")
    prev = subprocess.run([gh, "release", "view", "--json", "tagName", "-q", ".tagName"],
                          cwd=ROOT, capture_output=True, text=True)
    prev_tag = prev.stdout.strip() if prev.returncode == 0 else ""
    patch = make_patch(gh, prev_tag, ver, dist, new_mf)
    assets = [str(setup), str(mf_path)] + ([str(patch)] if patch else [])

    run(["git", "add", "-A"], check=True)
    run(["git", "commit", "-q", "-m", f"Версия {ver}"])          # «нечего коммитить» — не ошибка
    if run(["git", "push", "-q"]).returncode:
        fail("не удалось отправить код на GitHub")
    if run([gh, "release", "create", f"v{ver}", *assets, "--title", f"Нарезчик {ver}",
            "--notes", notes]).returncode:
        fail("не удалось создать релиз")
    print(f"\nГотово: версия {ver} выпущена. Программы обновятся при следующем запуске.")


if __name__ == "__main__":
    main()

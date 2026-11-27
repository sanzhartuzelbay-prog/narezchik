"""
Скачивает ffmpeg/ffprobe и libmpv-2.dll для Windows в папку bin.
Запускается автоматически из run.bat, если чего-то не хватает.
Можно запустить и вручную:  .venv\\Scripts\\python setup_deps.py
"""
import json
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

BIN = Path(__file__).resolve().parent / "bin"

FFMPEG_URLS = [
    # стабильная сборка с libx264/libx265
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    # запасной вариант
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
]
MPV_RELEASES_API = "https://api.github.com/repos/shinchiro/mpv-winbuild-cmake/releases/latest"


def download(url, dest: Path):
    print(f"Скачиваю {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "cutter-setup"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                print(f"\r  {done / total * 100:5.1f}%  ({done // 1048576} из {total // 1048576} МБ)",
                      end="", flush=True)
    print()


def find_file(root: Path, names):
    for name in names:
        for p in root.rglob(name):
            return p
    return None


def get_ffmpeg():
    if (BIN / "ffmpeg.exe").exists() and (BIN / "ffprobe.exe").exists():
        return
    last_error = None
    for url in FFMPEG_URLS:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            try:
                download(url, tmp / "ffmpeg.zip")
                with zipfile.ZipFile(tmp / "ffmpeg.zip") as z:
                    z.extractall(tmp / "x")
                for exe in ("ffmpeg.exe", "ffprobe.exe"):
                    src = find_file(tmp / "x", [exe])
                    if not src:
                        raise RuntimeError(f"в архиве нет {exe}")
                    shutil.copy2(src, BIN / exe)
                print("ffmpeg готов")
                return
            except Exception as e:  # noqa
                last_error = e
                print(f"  не получилось: {e}")
    raise RuntimeError(f"Не удалось скачать ffmpeg: {last_error}")


def get_mpv():
    if (BIN / "libmpv-2.dll").exists():
        return
    import py7zr  # ставится из requirements.txt

    req = urllib.request.Request(MPV_RELEASES_API, headers={"User-Agent": "cutter-setup"})
    with urllib.request.urlopen(req, timeout=60) as r:
        release = json.load(r)
    assets = [a for a in release.get("assets", [])
              if a["name"].startswith("mpv-dev-x86_64-") and "-v3-" not in a["name"]
              and a["name"].endswith(".7z")]
    if not assets:
        raise RuntimeError("не нашёл mpv-dev-x86_64-*.7z в последнем релизе")
    asset = assets[0]
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        archive = tmp / asset["name"]
        download(asset["browser_download_url"], archive)
        with py7zr.SevenZipFile(archive) as z:
            z.extractall(tmp / "x")
        dll = find_file(tmp / "x", ["libmpv-2.dll", "mpv-2.dll"])
        if not dll:
            raise RuntimeError("в архиве нет libmpv-2.dll")
        shutil.copy2(dll, BIN / "libmpv-2.dll")
    print("mpv готов")


def main():
    BIN.mkdir(exist_ok=True)
    ok = True
    for name, fn in (("ffmpeg", get_ffmpeg), ("mpv", get_mpv)):
        try:
            fn()
        except Exception as e:  # noqa
            ok = False
            print(f"\nОШИБКА ({name}): {e}")
    if not ok:
        print("\nМожно скачать вручную и положить в папку bin:\n"
              "  ffmpeg.exe и ffprobe.exe — https://www.gyan.dev/ffmpeg/builds/ (release essentials)\n"
              "  libmpv-2.dll — https://github.com/shinchiro/mpv-winbuild-cmake/releases (mpv-dev-x86_64-...7z)")
        sys.exit(1)


if __name__ == "__main__":
    main()

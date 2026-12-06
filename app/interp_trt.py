"""
Движок «TensorRT» для вкладки «Плавность» (только видеокарты NVIDIA).

Lumon не тянет PyTorch внутрь себя: по кнопке ставится отдельный Python в
%APPDATA%\\Нарезчик\\tools\\trt (≈4 ГБ скачать, ≈7 ГБ на диске): Python 3.12 embeddable,
torch (CUDA 13), torch-tensorrt, веса RIFE 4.26 из vs-rife. Сам расчёт — app/trt_worker/worker.py:
кадры идут ffmpeg → память → TensorRT → память → ffmpeg, без PNG на диске.
Движок TensorRT собирается под видеокарту и разрешение один раз и кладётся в tools\\trt\\engines.
"""
import json
import os
import shutil
import subprocess
import time
import urllib.request
import uuid
import zipfile
from fractions import Fraction
from pathlib import Path

from .ffmpeg_tools import APP_DIR, FROZEN, Cancelled, ToolError, _NO_WINDOW, _cmdline, find_tool

ROOT = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "tools" / "trt"
PY_DIR = ROOT / "python"
PY = PY_DIR / "python.exe"
WEIGHTS = ROOT / "models" / "flownet_v4.26.pkl"
ENGINES = ROOT / "engines"
OK_FLAG = ROOT / "installed.json"

PY_ZIP = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
GET_PIP = "https://bootstrap.pypa.io/get-pip.py"
TORCH_INDEX = "https://download.pytorch.org/whl/cu130"
TORCH = "torch==2.14.1"
TORCH_TRT = "torch-tensorrt==2.14.0"
WEIGHTS_URL = "https://github.com/HolyWu/vs-rife/releases/download/model/flownet_v4.26.pkl"


def worker_dir():
    return (APP_DIR / "trt_worker") if FROZEN else (APP_DIR / "app" / "trt_worker")


def installed():
    return OK_FLAG.exists() and PY.exists() and WEIGHTS.exists()


def is_nvidia():
    try:
        r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=5,
                           creationflags=_NO_WINDOW)
        return r.returncode == 0 and "GPU" in r.stdout
    except (OSError, subprocess.SubprocessError):
        return False


# ------------------------------------------------------------------ установка
def _download(url, dst, cancel, progress=None):
    req = urllib.request.Request(url, headers={"User-Agent": "Lumon"})
    tmp = Path(str(dst) + ".part")
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            if cancel.is_set():
                raise Cancelled()
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if progress and total:
                progress(got / total)
    os.replace(tmp, dst)


def _pip(args, cancel, status, log, label):
    """pip в отдельном процессе; в строку статуса — его последняя осмысленная строка."""
    # длинный таймаут и повторы: на файле PyTorch 2,5 ГБ короткий таймаут pip (15 с) обрывал установку
    cmd = [str(PY), "-m", "pip", "--disable-pip-version-check", "--no-cache-dir",
           "--progress-bar", "off", "--no-warn-script-location",
           "--timeout", "120", "--retries", "10"] + args
    log(_cmdline(cmd))
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):   # не тянуть чужой Python
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", creationflags=_NO_WINDOW, bufsize=1,
                         env=env)
    tail = []
    logf = open(ROOT / "install.log", "a", encoding="utf-8")
    logf.write(time.strftime("\n%Y-%m-%d %H:%M:%S > ") + _cmdline(cmd) + "\n")
    for line in p.stdout:
        logf.write(line)
        logf.flush()
        if cancel.is_set():
            p.kill()
            p.wait()
            logf.close()
            raise Cancelled()
        line = line.strip()
        if not line:
            continue
        tail.append(line)
        del tail[:-40]
        if line.startswith(("Downloading", "Collecting", "Installing", "Successfully")):
            status(f"{label}: {line[:110]}")
    p.wait()
    logf.close()
    if p.returncode != 0:
        raise ToolError(f"Не удалось установить {label}",
                        "\n".join(tail[-30:]) + f"\n\nПолный лог: {ROOT / 'install.log'}")


def _has(mod):
    return subprocess.run([str(PY), "-c", f"import {mod}"], capture_output=True,
                          creationflags=_NO_WINDOW).returncode == 0


def install(cancel, progress, status, log=lambda s: None):
    ROOT.mkdir(parents=True, exist_ok=True)
    # 1. Python
    if not PY.exists():
        status("Скачиваю Python 3.12 (11 МБ)…")
        z = ROOT / "python.zip"
        _download(PY_ZIP, z, cancel, lambda p: progress(0.02 * p))
        shutil.rmtree(PY_DIR, ignore_errors=True)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(PY_DIR)
        z.unlink()
        for pth in PY_DIR.glob("python*._pth"):        # включить site-packages
            text = pth.read_text(encoding="utf-8").replace("#import site", "import site")
            if "Lib\\site-packages" not in text:
                text += "\nLib\\site-packages\n"
            pth.write_text(text, encoding="utf-8")
    progress(0.03)
    # 2. pip
    if not (PY_DIR / "Lib" / "site-packages" / "pip").exists():
        status("Ставлю pip…")
        gp = ROOT / "get-pip.py"
        _download(GET_PIP, gp, cancel)
        r = subprocess.run([str(PY), str(gp), "--no-warn-script-location", "--no-cache-dir"],
                           capture_output=True, text=True, creationflags=_NO_WINDOW)
        gp.unlink(missing_ok=True)
        if r.returncode != 0:
            raise ToolError("Не удалось поставить pip", (r.stdout + r.stderr)[-3000:])
    progress(0.05)
    # 3. PyTorch (≈2,5 ГБ) и TensorRT (≈1,5 ГБ)
    # (уже стоящее не качаем заново — после обрыва установка продолжается с места)
    if not _has("torch"):
        status("Скачиваю PyTorch с CUDA (~2,5 ГБ), это надолго…")
        _pip(["install", TORCH, "numpy", "--index-url", TORCH_INDEX,
              "--extra-index-url", "https://pypi.org/simple"], cancel, status, log, "PyTorch")
    progress(0.6)
    if not _has("torch_tensorrt"):
        status("Скачиваю TensorRT (~1,5 ГБ)…")
        # pypi.nvidia.com — там настоящие колёса tensorrt-cu13-libs; на PyPI лежит лишь
        # «заглушка», которую встроенный Python собрать не может (wheel_stub не найден)
        _pip(["install", TORCH_TRT, "--extra-index-url", TORCH_INDEX,
              "--extra-index-url", "https://pypi.nvidia.com"], cancel, status, log, "TensorRT")
    progress(0.92)
    # 4. веса RIFE 4.26
    if not WEIGHTS.exists():
        status("Скачиваю модель RIFE 4.26 (24 МБ)…")
        WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
        _download(WEIGHTS_URL, WEIGHTS, cancel, lambda p: progress(0.92 + 0.05 * p))
    # 5. проверка
    status("Проверяю видеокарту…")
    r = subprocess.run([str(PY), "-c",
                        "import torch, tensorrt, torch_tensorrt; "
                        "print(torch.__version__, tensorrt.__version__, torch.cuda.is_available(), "
                        "torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')"],
                       capture_output=True, text=True, creationflags=_NO_WINDOW, timeout=300)
    log(r.stdout + r.stderr[-2000:])
    if r.returncode != 0 or "True" not in r.stdout:
        raise ToolError("PyTorch установлен, но видеокарта NVIDIA не видна (CUDA недоступна)",
                        (r.stdout + r.stderr)[-3000:])
    OK_FLAG.write_text(json.dumps({"versions": r.stdout.strip(), "time": time.time()},
                                  ensure_ascii=False), encoding="utf-8")
    progress(1.0)
    status("✅ TensorRT установлен. Первый запуск под новое разрешение готовит движок несколько минут.")


# ------------------------------------------------------------------ расчёт
def run(job, info, rate, q, out_rate, a, dur, out, encs, progress, status, log, cancel, work):
    """Одно задание через TensorRT. Видео без звука → work/video.mkv, потом звук → out."""
    from .interp import _Bg, _check
    if not installed():
        raise ToolError("TensorRT не установлен", "Нажмите «Установить TensorRT».")
    ff = find_tool("ffmpeg")
    w, h = info.width, info.height
    fr = f"{out_rate.numerator}/{out_rate.denominator}"
    vf = "[0:v:0]setpts=PTS-STARTPTS"
    if job.scene_detect:
        vf += (",split=2[a][b];[b]scale=320:-2,"
               f"select='gt(scene,{job.scene_threshold})+eq(n,0)',showinfo[s];[a]format=rgb24[o]")
    else:
        vf += ",format=rgb24[o]"
    dec = [ff, "-hide_banner", "-nostdin", "-loglevel", "info"]
    if job.start is not None:
        dec += ["-ss", f"{a:.3f}"]
    dec += ["-i", job.src, "-t", f"{dur:.3f}", "-filter_complex", vf,
            "-map", "[o]", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    if job.scene_detect:
        dec += ["-map", "[s]", "-f", "null", "-"]
    video = work / "video.mkv"
    enc = [ff, "-hide_banner", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{w}x{h}", "-framerate", fr, "-i", "-"] + encs[0] + \
          ["-pix_fmt", "yuv420p", "-color_range", "tv", str(video)]
    cfg = {"width": w, "height": h, "rate": f"{rate.numerator}/{rate.denominator}",
           "factor": f"{q.numerator}/{q.denominator}", "weights": str(WEIGHTS),
           "engines": str(ENGINES), "decode_cmd": dec, "encode_cmd": enc, "trt": True,
           "frames_est": int(dur * float(rate)) + 1}
    cfg_path = work / "trt.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    log(_cmdline(dec))
    log(_cmdline(enc))
    p = _Bg([str(PY), "-u", str(worker_dir() / "worker.py"), str(cfg_path)], log)
    t0 = None
    tail = []

    def take():
        batch = p.lines[:]
        del p.lines[:len(batch)]
        tail.extend(batch)
        del tail[:-60]
        return batch
    try:
        while True:
            finished = p.done()
            _check()
            for line in take():
                if line.startswith("PROG "):
                    d, t = (int(x) for x in line.split()[1:3])
                    if t0 is None:
                        t0 = time.time() - 0.001
                    progress(0.97 * d / max(1, t))
                    if d > 5:
                        left = (time.time() - t0) / d * (t - d)
                        fps = d / (time.time() - t0)
                        status(f"TensorRT: {d}/{t} кадров · {fps:.1f} к/с · осталось "
                               f"~{int(left // 60)}:{int(left % 60):02d}")
                elif line.startswith("STAGE "):
                    status(line[6:])
                elif line.startswith("INFO "):
                    log(line[5:])
            if finished:
                break
            time.sleep(0.25)
        p.t.join(3)
        for line in take():
            if line.startswith("INFO "):
                log(line[5:])
        if p.p.returncode != 0:
            msg = [x for x in tail if not x.startswith(("PROG ", "STAGE "))]
            raise ToolError("TensorRT завершился с ошибкой", "\n".join(msg[-40:]))
    finally:
        p.kill()
    status("Добавляю звук…")
    cmd = [ff, "-hide_banner", "-nostdin", "-y", "-i", str(video)]
    audio = []
    if info.audio and not job.slowmo:
        if job.start is not None:
            cmd += ["-ss", f"{a:.3f}"]
        cmd += ["-t", f"{dur:.3f}", "-i", job.src]
        audio = ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += ["-map", "0:v", "-c:v", "copy", "-movflags", "+faststart"] + audio + [str(out)]
    from .interp import _run
    _run(cmd, log, None, "ffmpeg (звук)")

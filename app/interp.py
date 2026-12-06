"""
Плавность: интерполяция кадров нейросетью RIFE (rife-ncnn-vulkan, работает на любой
видеокарте через Vulkan) — повышает FPS (×2, ×3, ×4, до 60/120 к/с) или делает замедление.

Порядок работы одного задания:
  1. ffmpeg достаёт кадры отрезка в PNG и тут же ищет склейки сцен (второй, маленький поток);
  2. rife-ncnn-vulkan рисует промежуточные кадры;
  3. кадры, попавшие между двумя разными сценами, заменяются ближайшим настоящим кадром
     (иначе на склейке видно «месиво» из двух сцен);
  4. ffmpeg собирает видео (h264_nvenc, если не вышло — libx264) и добавляет звук.

RIFE скачивается при первом использовании: из архива на GitHub (~830 МБ со всеми моделями)
по HTTP Range берутся только программа и нужная модель (~15 МБ).
Папка: %APPDATA%\\Нарезчик\\tools\\rife (Roaming — её видят и программа, и служебные скрипты).
"""
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .ffmpeg_tools import APP_DIR, Cancelled, ToolError, _NO_WINDOW, _cmdline, find_tool, probe

RIFE_ZIP = "https://github.com/TNTwise/rife-ncnn-vulkan/releases/download/20250112/windows.zip"
TOOLS = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "tools" / "rife"
EXE = "rife-ncnn-vulkan.exe"

# (папка модели, название в списке)
MODELS = [
    ("rife-v4.26", "RIFE 4.26 — лучшее качество"),
    ("rife-v4.25-lite", "RIFE 4.25 lite — быстрее"),
    ("rife-v4.6", "RIFE 4.6 — самая быстрая"),
]
DEFAULT_MODEL = MODELS[0][0]

# Свой флаг отмены: общий CANCEL экрана нарезки не трогаем, чтобы задачи не мешали друг другу
CANCEL = threading.Event()


def _check():
    if CANCEL.is_set():
        raise Cancelled()


# ------------------------------------------------------------------ установка RIFE
def exe_path():
    for p in (TOOLS / EXE, APP_DIR / "bin" / "rife" / EXE):
        if p.exists():
            return p
    return None


def model_dir(model):
    for base in (TOOLS, APP_DIR / "bin" / "rife"):
        d = base / model
        if (d / "flownet.param").exists() and (d / "flownet.bin").exists():
            return d
    return None


def installed(model=DEFAULT_MODEL):
    return exe_path() is not None and model_dir(model) is not None


class _HttpFile:
    """Файл по ссылке только для чтения: zipfile читает из него нужные куски через Range."""

    def __init__(self, url, counter):
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Lumon"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.url = r.geturl()
            self.size = int(r.headers["Content-Length"])
        self.pos = 0
        self.counter = counter

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else (self.pos + off if whence == 1 else self.size + off)
        return self.pos

    def read(self, n=-1):
        _check()
        if n is None or n < 0:
            n = self.size - self.pos
        if n == 0 or self.pos >= self.size:
            return b""
        end = min(self.size, self.pos + n) - 1
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={self.pos}-{end}",
                                                        "User-Agent": "Lumon"})
        out = bytearray()
        with urllib.request.urlopen(req, timeout=60) as r:
            while True:
                _check()
                chunk = r.read(1 << 18)
                if not chunk:
                    break
                out += chunk
                self.counter(len(chunk))
        self.pos += len(out)
        return bytes(out)


def install(models, progress=None, status=None):
    """Скачать программу RIFE и модели, которых ещё нет."""
    need_exe = exe_path() is None
    models = [m for m in models if model_dir(m) is None]
    if not need_exe and not models:
        return
    if status:
        status("Подключаюсь к GitHub…")
    done = [0]
    total = [1]

    def counter(n):
        done[0] += n
        if progress:
            progress(min(1.0, done[0] / total[0]))

    z = zipfile.ZipFile(_HttpFile(RIFE_ZIP, lambda n: None))
    # корень архива — папка, где лежит программа (в архиве она на несколько уровней вглубь)
    root = next((i.filename[:-len(EXE)] for i in z.infolist()
                 if i.filename.lower().endswith("/" + EXE) or i.filename.lower() == EXE), None)
    if root is None:
        raise ToolError("В архиве RIFE не нашлась программа rife-ncnn-vulkan.exe", RIFE_ZIP)
    want = []
    for info in z.infolist():
        if info.is_dir() or not info.filename.startswith(root):
            continue
        rel = info.filename[len(root):]
        parts = rel.split("/")
        if need_exe and len(parts) == 1 and rel.lower().endswith((".exe", ".dll")):
            want.append((info, rel))
        elif len(parts) == 2 and parts[0] in models:
            want.append((info, rel))
    missing = [m for m in models if not any(r.startswith(m + "/") for _, r in want)]
    if missing:
        raise ToolError("В архиве RIFE нет модели " + ", ".join(missing), RIFE_ZIP)
    total[0] = max(1, sum(i.compress_size for i, _ in want))
    z.fp.counter = counter
    tmp = TOOLS.parent / f"rife_part_{uuid.uuid4().hex[:6]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        for info, rel in want:
            if status:
                status(f"Скачиваю RIFE: {rel} ({info.compress_size / 1e6:.1f} МБ)…")
            dst = tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dst, "wb") as f:
                shutil.copyfileobj(src, f, 1 << 20)
        TOOLS.mkdir(parents=True, exist_ok=True)
        for p in tmp.rglob("*"):
            if p.is_file():
                d = TOOLS / p.relative_to(tmp)
                d.parent.mkdir(parents=True, exist_ok=True)
                os.replace(p, d)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ задание
@dataclass
class Job:
    src: str
    start: float | None = None      # отрезок, сек; None — весь файл
    end: float | None = None
    mode: str = "x2"                # x2 … x10 / fps
    target_fps: float = 60.0        # для mode == "fps"
    slowmo: bool = False            # вместо повышения FPS — замедление (FPS как у исходника)
    model: str = DEFAULT_MODEL
    scene_detect: bool = True
    scene_threshold: float = 0.3    # 0..1, чем меньше — тем больше склеек находится
    out_path: str = ""
    quality: int = 18               # CQ/CRF: меньше — лучше и тяжелее

    def tag(self):
        """Короткая метка для имени файла: x2, 60fps, slowmo_x4."""
        t = f"{self.target_fps:g}fps" if self.mode == "fps" else self.mode
        return ("slowmo_" + t) if self.slowmo else t

    def describe(self):
        if self.mode == "fps":
            m = f"до {self.target_fps:g} к/с"
        else:
            m = "×" + self.mode[1:]
        if self.slowmo:
            m = "замедление " + ("×" + self.mode[1:] if self.mode != "fps" else m)
        return m


def _rate(info):
    raw = info.video.raw if info.video else {}
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            fr = Fraction(raw.get(key, "0/1"))
            if 0 < fr <= 240:
                return fr.limit_denominator(100000)
        except (ValueError, ZeroDivisionError):
            pass
    return Fraction(info.fps).limit_denominator(1001)


def default_out(job, info=None):
    src = Path(job.src)
    tag = job.tag()
    if job.start is not None:
        tag = f"{int(job.start // 60):02d}m{job.start % 60:04.1f}s_{tag}"
    return str(src.with_name(f"{src.stem} [{tag} RIFE].mp4"))


def _popen(cmd):
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", creationflags=_NO_WINDOW, bufsize=1)


def _run(cmd, log, watch=None, label=""):
    """Запустить процесс, пока идёт — вызывать watch() (прогресс). Вернуть хвост stderr."""
    log(_cmdline(cmd))
    p = _popen(cmd)
    lines = []

    def reader():
        for line in p.stderr:
            lines.append(line.rstrip())
            if len(lines) > 600:
                del lines[:300]
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    while p.poll() is None:
        if CANCEL.is_set():
            p.kill()
            p.wait()
            raise Cancelled()
        if watch:
            watch()
        time.sleep(0.25)
    t.join(2)
    if watch:
        watch()
    tail = "\n".join(lines[-40:])
    if p.returncode != 0:
        raise ToolError(f"{label or Path(cmd[0]).name} завершился с ошибкой",
                        tail + "\n\n" + _cmdline(cmd))
    return "\n".join(lines)


def _count(folder):
    try:
        with os.scandir(folder) as it:
            return sum(1 for _ in it)
    except OSError:
        return 0


def _free_vram_mb():
    """Свободная память видеокарты NVIDIA, МБ (None — не NVIDIA или nvidia-smi нет)."""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5, creationflags=_NO_WINDOW)
        return int(r.stdout.split()[0]) if r.returncode == 0 else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _gpu_threads(pixels, log):
    """
    Сколько кадров RIFE считает одновременно. Каждый поток на 4K занимает ~4 ГБ видеопамяти;
    если не влезает, драйвер уводит память в общую (оперативку) и всё замедляется в 10–20 раз
    (так и было: 4K, два потока, After Effects и др. заняли память → 6 с на кадр).
    """
    per_mb = max(600, pixels * 3.8e9 / (3840 * 2160) / 2**20)   # ~3,8 ГБ на поток для 4K
    free = _free_vram_mb()
    cap = 1 if pixels > 2560 * 1440 else 2
    n = cap if free is None else max(1, min(cap, int(free * 0.85 // per_mb)))
    log(f"Видеопамять свободно: {free} МБ, потоков RIFE: {n}")
    return n


def run(job: Job, progress=None, status=None, log=None):
    """Выполнить задание. Возвращает путь готового файла."""
    progress = progress or (lambda p: None)
    status = status or (lambda s: None)
    log = log or (lambda s: None)
    CANCEL.clear()
    exe, mdir = exe_path(), model_dir(job.model)
    if exe is None or mdir is None:
        raise ToolError("RIFE не установлен", "Нажмите «Скачать RIFE».")
    info = probe(job.src)
    if info.video is None:
        raise ToolError("В файле нет видео", job.src)
    rate = _rate(info)
    a = max(0.0, job.start or 0.0)
    b = job.end if job.end is not None else info.duration
    dur = max(0.05, b - a)
    out = Path(job.out_path or default_out(job, info))
    out.parent.mkdir(parents=True, exist_ok=True)

    # место на диске: кадры PNG до и после (грубо — половина сырого RGB на кадр)
    n_est = int(dur * float(rate)) + 2
    mult = int(job.mode[1:]) if job.mode != "fps" else max(1.0, job.target_fps / float(rate))
    need = n_est * (1 + mult) * info.width * info.height * 3 * 0.55
    work = out.parent / f".lumon_rife_{uuid.uuid4().hex[:8]}"
    free = shutil.disk_usage(out.parent).free
    if need > free * 0.9:
        raise ToolError(f"Мало места на диске {out.anchor}: нужно ~{need / 1e9:.1f} ГБ, "
                        f"свободно {free / 1e9:.1f} ГБ",
                        "Выберите отрезок короче или папку на другом диске.")
    fin, fout = work / "in", work / "out"
    fin.mkdir(parents=True)
    fout.mkdir()
    try:
        # ---- 1. кадры + склейки сцен (один проход декодера)
        status("1/3 Достаю кадры…")
        ff = find_tool("ffmpeg")
        vf = "[0:v:0]setpts=PTS-STARTPTS,split=2[a][b];[b]scale=320:-2,select='gt(scene,{t})',showinfo[s]".format(
            t=job.scene_threshold) if job.scene_detect else "[0:v:0]null[a]"
        cmd = [ff, "-hide_banner", "-nostdin", "-y"]
        if job.start is not None:
            cmd += ["-ss", f"{a:.3f}"]
        cmd += ["-i", job.src, "-t", f"{dur:.3f}", "-filter_complex", vf,
                "-map", "[a]", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
                "-compression_level", "1", str(fin / "%08d.png")]
        if job.scene_detect:
            cmd += ["-map", "[s]", "-f", "null", "-"]
        text = _run(cmd, log, lambda: progress(0.12 * min(1.0, _count(fin) / n_est)),
                    "ffmpeg (кадры)")
        n = _count(fin)
        if n < 2:
            raise ToolError("В отрезке меньше двух кадров", text[-2000:])
        cuts = set()
        if job.scene_detect:
            for m in re.finditer(r"pts_time:\s*([\d.]+)", text):
                i = int(round(float(m.group(1)) * float(rate)))   # первый кадр новой сцены
                if 0 < i < n:
                    cuts.add(i)
        log(f"Кадров: {n}, склеек: {len(cuts)}")

        # ---- 2. RIFE
        if job.mode == "fps":
            M = max(n + 1, int(round(n * job.target_fps / float(rate))))
            out_rate = Fraction(job.target_fps).limit_denominator(1001)
        else:
            k = int(job.mode[1:])
            M = n * k
            out_rate = rate * k
        if job.slowmo:
            out_rate = rate
        status(f"2/3 RIFE рисует кадры: {n} → {M}…")
        uhd = info.width * info.height > 2560 * 1440
        procs = _gpu_threads(info.width * info.height, log)
        cmd = [str(exe), "-i", str(fin), "-o", str(fout), "-m", str(mdir), "-n", str(M),
               "-j", f"2:{procs}:4", "-f", "%08d.png"]
        if uhd:
            cmd.append("-u")
        t0 = time.time()

        def watch():
            c = _count(fout)
            progress(0.12 + 0.78 * min(1.0, c / M))
            if c > 5:
                left = (time.time() - t0) / c * (M - c)
                status(f"2/3 RIFE: {c}/{M} кадров · осталось ~{int(left // 60)}:{int(left % 60):02d}")
        _run(cmd, log, watch, "RIFE")
        made = sorted(os.listdir(fout))
        if len(made) < M * 0.98:
            raise ToolError(f"RIFE сделал только {len(made)} кадров из {M}",
                            "Возможно, видеокарта без Vulkan или не хватило памяти.")

        # ---- 3. склейки: промежуточный кадр между разными сценами → ближайший настоящий
        if cuts:
            scale = n / M
            fixed = 0
            for i in range(M):
                fx = i * scale
                sx = int(fx)
                frac = fx - sx
                if frac > 1e-6 and sx + 1 in cuts and sx + 1 < n:
                    srcf = fin / f"{(sx + (1 if frac >= 0.5 else 0)) + 1:08d}.png"
                    dst = fout / f"{i + 1:08d}.png"
                    if srcf.exists():
                        shutil.copyfile(srcf, dst)
                        fixed += 1
            log(f"Кадров на склейках заменено: {fixed}")

        # ---- 4. сборка видео
        status("3/3 Собираю видео…")
        fr = f"{out_rate.numerator}/{out_rate.denominator}"
        base = [ff, "-hide_banner", "-nostdin", "-y", "-framerate", fr,
                "-i", str(fout / "%08d.png")]
        audio = []
        if info.audio and not job.slowmo:
            if job.start is not None:
                base += ["-ss", f"{a:.3f}"]
            base += ["-t", f"{dur:.3f}", "-i", job.src]
            audio = ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]
        tail = ["-map", "0:v", "-pix_fmt", "yuv420p", "-color_range", "tv",
                "-movflags", "+faststart"] + audio + [str(out)]
        encs = [["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(job.quality),
                 "-b:v", "0"],
                ["-c:v", "libx264", "-preset", "medium", "-crf", str(job.quality - 2)]]
        if info.width > 4096 or info.height > 4096:
            encs[0][1] = "hevc_nvenc"
            encs[1] = ["-c:v", "libx265", "-preset", "medium", "-crf", str(job.quality)]
        last = None
        frames = len(made)
        for enc in encs:
            try:
                _run(base + enc + tail, log, None, "ffmpeg (сборка)")
                last = None
                break
            except Cancelled:
                raise
            except ToolError as e:
                last = e
                log(f"Кодировщик {enc[1]} не сработал, пробую следующий")
        if last is not None:
            raise last
        progress(1.0)
        status(f"✅ Готово: {out.name} ({frames} кадров, {float(out_rate):.3f} к/с)")
        return str(out)
    finally:
        shutil.rmtree(work, ignore_errors=True)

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
from concurrent.futures import ThreadPoolExecutor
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
    engine: str = "vulkan"          # vulkan (rife-ncnn-vulkan) / trt (TensorRT, NVIDIA)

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
    # 4K — 1 поток, 1440p — 2, 1080p и меньше — до 4: на 1080p с двумя потоками видеокарта
    # загружена лишь на 75–90% (замер 2026-12-06: ~42 к/с на RTX 4070 Super, 2 ГБ видеопамяти)
    cap = 1 if pixels > 2560 * 1440 else (2 if pixels > 1920 * 1088 else 4)
    n = cap if free is None else max(1, min(cap, int(free * 0.85 // per_mb)))
    log(f"Видеопамять свободно: {free} МБ, потоков RIFE: {n}")
    return n


_NVENC_OK = {}


def _encoders(info, quality):
    """Кодировщики по порядку: NVENC (если видеокарта его даёт), потом процессорный."""
    big = info.width > 4096 or info.height > 4096
    nv = "hevc_nvenc" if big else "h264_nvenc"
    cpu = (["-c:v", "libx265", "-preset", "medium", "-crf", str(quality)] if big else
           ["-c:v", "libx264", "-preset", "medium", "-crf", str(quality - 2)])
    if nv not in _NVENC_OK:
        try:
            r = subprocess.run([find_tool("ffmpeg"), "-hide_banner", "-v", "error", "-f", "lavfi",
                                "-i", "color=black:s=256x256:d=0.1", "-c:v", nv, "-f", "null", "-"],
                               capture_output=True, timeout=20, creationflags=_NO_WINDOW)
            _NVENC_OK[nv] = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _NVENC_OK[nv] = False
    gpu = ["-c:v", nv, "-preset", "p5", "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
    return [gpu, cpu] if _NVENC_OK[nv] else [cpu]


class _Bg:
    """Процесс в фоне (ffmpeg достаёт кадры), stderr копится, склейки сцен разбираются на лету."""

    def __init__(self, cmd, log):
        log(_cmdline(cmd))
        self.cmd = cmd
        self.p = _popen(cmd)
        self.lines = []
        self.cut_times = []
        self.t = threading.Thread(target=self._read, daemon=True)
        self.t.start()

    def _read(self):
        for line in self.p.stderr:
            line = line.rstrip()
            if "pts_time:" in line:
                m = re.search(r"pts_time:\s*([\d.]+)", line)
                if m:
                    self.cut_times.append(float(m.group(1)))
                continue
            self.lines.append(line)
            if len(self.lines) > 400:
                del self.lines[:200]

    def done(self):
        return self.p.poll() is not None

    def kill(self):
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()

    def check(self, label):
        self.p.wait()
        self.t.join(3)
        if self.p.returncode != 0:
            raise ToolError(f"{label} завершился с ошибкой",
                            "\n".join(self.lines[-40:]) + "\n\n" + _cmdline(self.cmd))


def _link(src, dst):
    try:
        os.link(src, dst)          # жёсткая ссылка: мгновенно и без лишнего места
    except OSError:
        shutil.copyfile(src, dst)


def run(job: Job, progress=None, status=None, log=None):
    """
    Выполнить задание конвейером. Возвращает путь готового файла.

    ffmpeg достаёт кадры в фоне; RIFE берёт их кусками (≈480 новых кадров для 4K, ≈1200 для
    меньших), пока следующий кусок ещё достаётся, а предыдущий уже кодируется в видео.
    Куски перекрываются на u кадров (u — знаменатель множителя FPS), чтобы промежуточные кадры
    на стыке были настоящими, и шаг времени в каждом куске был ровно 1/множитель.
    """
    progress = progress or (lambda p: None)
    status = status or (lambda s: None)
    log = log or (lambda s: None)
    CANCEL.clear()
    exe, mdir = exe_path(), model_dir(job.model)
    if job.engine != "trt" and (exe is None or mdir is None):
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

    # множитель кадров q (дробь): x2 → 2; 23.976 → 60 → 5/2 (выйдет 59.94, как и положено)
    if job.mode == "fps":
        q = (Fraction(job.target_fps).limit_denominator(1001) / rate).limit_denominator(8)
        if q <= 1:
            raise ToolError(f"У видео уже {float(rate):.3f} к/с — это не меньше {job.target_fps:g}",
                            "Выберите режим 2x или больший FPS.")
    else:
        q = Fraction(int(job.mode[1:]))
    u = q.denominator
    out_rate = rate if job.slowmo else rate * q
    pixels = info.width * info.height
    uhd = pixels > 2560 * 1440
    n_est = int(dur * float(rate)) + 2
    M_est = int(n_est * q)
    per_chunk = 480 if uhd else 1200                        # новых кадров на кусок
    c = max(u, int(round(per_chunk / float(q) / u)) * u)    # кадров исходника на кусок

    # место: все кадры исходника + до двух кусков результата (PNG ≈ половина сырого RGB)
    frame_b = pixels * 3 * 0.55
    need = (n_est + 2 * (c + u) * float(q) + c) * frame_b if job.engine != "trt" else 0
    work = out.parent / f".lumon_rife_{uuid.uuid4().hex[:8]}"
    free = shutil.disk_usage(out.parent).free
    if need > free * 0.9:
        raise ToolError(f"Мало места на диске {out.anchor}: нужно ~{need / 1e9:.1f} ГБ, "
                        f"свободно {free / 1e9:.1f} ГБ",
                        "Выберите отрезок короче или папку на другом диске.")
    if job.engine == "trt":
        from . import interp_trt
        work.mkdir(parents=True)
        try:
            interp_trt.run(job, info, rate, q, out_rate, a, dur, out, _encoders(info, job.quality),
                           progress, status, log, CANCEL, work)
            progress(1.0)
            status(f"✅ Готово: {out.name} ({float(out_rate):.3f} к/с, TensorRT)")
            return str(out)
        except BaseException:
            CANCEL.set()
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
    fin = work / "in"
    fin.mkdir(parents=True)
    ff = find_tool("ffmpeg")
    ext = None
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        # ---- кадры + склейки сцен: один проход декодера, идёт в фоне
        # +eq(n,0): кадр 0 всегда проходит — иначе без единой склейки выход null пуст и ffmpeg падает
        vf = ("[0:v:0]setpts=PTS-STARTPTS,split=2[a][b];[b]scale=320:-2,"
              f"select='gt(scene,{job.scene_threshold})+eq(n,0)',showinfo[s]") if job.scene_detect \
            else "[0:v:0]setpts=PTS-STARTPTS[a]"
        cmd = [ff, "-hide_banner", "-nostdin", "-y"]
        if job.start is not None:
            cmd += ["-ss", f"{a:.3f}"]
        cmd += ["-i", job.src, "-t", f"{dur:.3f}", "-filter_complex", vf,
                "-map", "[a]", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
                "-compression_level", "1", str(fin / "%08d.png")]
        if job.scene_detect:
            cmd += ["-map", "[s]", "-f", "null", "-"]
        ext = _Bg(cmd, log)

        procs = _gpu_threads(pixels, log)
        fr = f"{out_rate.numerator}/{out_rate.denominator}"
        encs = _encoders(info, job.quality)
        enc_ok = []                       # выбранный кодировщик (определяется на первом куске)

        def encode(folder, seg):
            tries = enc_ok or encs
            last = None
            for enc in tries:
                try:
                    _run([ff, "-hide_banner", "-nostdin", "-y", "-framerate", fr,
                          "-i", str(folder / "%08d.png")] + enc +
                         ["-pix_fmt", "yuv420p", "-color_range", "tv", str(seg)],
                         log, None, "ffmpeg (сборка)")
                    if not enc_ok:
                        enc_ok.append(enc)
                    shutil.rmtree(folder, ignore_errors=True)
                    return
                except Cancelled:
                    raise
                except ToolError as e:
                    last = e
                    log(f"Кодировщик {enc[1]} не сработал, пробую следующий")
            raise last

        def frame(i):                     # i — номер кадра исходника с 0
            return fin / f"{i + 1:08d}.png"

        segs, pending = [], None
        s, idx, made, n = 0, 0, 0, None
        t0 = time.time()
        while True:
            # ждём, пока ffmpeg достанет кадры куска (+2 про запас, чтобы последний дописался)
            want = s + c + u
            while True:
                _check()
                if ext.done():
                    ext.check("ffmpeg (кадры)")
                    n = _count(fin)
                    break
                if frame(want + 1).exists():
                    break
                status(f"Достаю кадры… {_count(fin)}/{n_est}" if made == 0 else
                       f"RIFE ждёт кадры с диска… ({made}/{M_est})")
                time.sleep(0.2)
            if n is not None and n < 2:
                raise ToolError("В отрезке меньше двух кадров", "\n".join(ext.lines[-20:]))
            last = n is not None and want >= n
            count = (n - s) if last else c + u
            cuts = {int(round(t * float(rate))) for t in ext.cut_times}
            cin, cout = work / f"c{idx}_in", work / f"c{idx}_out"
            cin.mkdir()
            cout.mkdir()
            for k in range(count):
                _link(frame(s + k), cin / f"{k + 1:08d}.png")
            if count < 2:                 # хвост из одного кадра — просто повторить его
                numframe = keep = max(1, int(round(float(q))))
                for k in range(keep):
                    shutil.copyfile(frame(s), cout / f"{k + 1:08d}.png")
            else:
                numframe = int(round(count * q)) if last else int(count * q)
                keep = numframe if last else int(c * q)
                rcmd = [str(exe), "-i", str(cin), "-o", str(cout), "-m", str(mdir),
                        "-n", str(numframe), "-j", f"{min(4, procs + 1)}:{procs}:{2 * procs + 2}", "-f", "%08d.png"]
                if uhd:
                    rcmd.append("-u")
                base_made = made

                def watch():
                    done_now = base_made + min(keep, _count(cout))
                    total = max(M_est, done_now + 1)
                    progress(0.97 * done_now / total)
                    if done_now > 5:
                        left = (time.time() - t0) / done_now * (total - done_now)
                        status(f"RIFE: {done_now}/{total} кадров · осталось "
                               f"~{int(left // 60)}:{int(left % 60):02d}")
                _run(rcmd, log, watch, "RIFE")
                got = _count(cout)
                if got < numframe * 0.98:
                    raise ToolError(f"RIFE сделал только {got} кадров из {numframe}",
                                    "Возможно, видеокарта без Vulkan или не хватило памяти.")
                for k in range(keep, got):            # хвост — это начало следующего куска
                    try:
                        os.remove(cout / f"{k + 1:08d}.png")
                    except OSError:
                        pass
                # склейка сцен: промежуточный кадр между разными сценами → ближайший настоящий
                step = count / numframe
                for j in range(keep):
                    fx = j * step
                    sx = int(fx)
                    frac = fx - sx
                    g = s + sx                        # кадр исходника слева
                    if frac > 1e-6 and g + 1 in cuts:
                        src = frame(g + (1 if frac >= 0.5 else 0))
                        if src.exists():
                            shutil.copyfile(src, cout / f"{j + 1:08d}.png")
            shutil.rmtree(cin, ignore_errors=True)
            made += keep
            if pending is not None:
                pending.result()                      # не больше одного куска в очереди
            seg = work / f"seg{idx:04d}.mkv"
            segs.append(seg)
            pending = pool.submit(encode, cout, seg)
            idx += 1
            if last:
                break
            s += c
        status("Собираю видео…")
        pending.result()
        log(f"Кадров исходника: {n}, новых: {made}, кусков: {idx}, склеек: {sum(1 for x in ext.cut_times if x > 0)}")

        # ---- склеить куски без перекодирования и добавить звук
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in segs), encoding="utf-8")
        cmd = [ff, "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
        audio = []
        if info.audio and not job.slowmo:
            if job.start is not None:
                cmd += ["-ss", f"{a:.3f}"]
            cmd += ["-t", f"{dur:.3f}", "-i", job.src]
            audio = ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]
        cmd += ["-map", "0:v", "-c:v", "copy", "-movflags", "+faststart"] + audio + [str(out)]
        _run(cmd, log, None, "ffmpeg (склейка)")
        progress(1.0)
        status(f"✅ Готово: {out.name} ({made} кадров, {float(out_rate):.3f} к/с)")
        return str(out)
    except BaseException:
        CANCEL.set()                      # остановить фоновую сборку куска
        raise
    finally:
        if ext is not None:
            ext.kill()
        pool.shutdown(wait=True)
        shutil.rmtree(work, ignore_errors=True)

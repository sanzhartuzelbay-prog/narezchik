"""
ДВИЖОК НАРЕЗКИ. Здесь вся логика того, как вырезается кусок.

Три режима:
  fast      — копирование без перекодирования. Начало прилипает к ближайшему
              ключевому кадру ДО выбранной точки (может захватить несколько лишних секунд).
  smart     — точно до кадра. Отрезок делится на 3 части:
                A  [начало .. первый ключевой кадр)       — перекодируется (обычно < 1-2 с)
                B  [первый ключевой .. последний ключевой) — копируется 1:1, БЕЗ потерь
                C  [последний ключевой .. конец)          — перекодируется (хвост)
              Потом части склеиваются.
  reencode  — перекодировать весь отрезок. Медленнее, но надёжно для любого файла.

Звук и субтитры во всех режимах копируются без изменений.

Термины:
  ключевой кадр — полный кадр, с которого можно начать воспроизведение.
  pts           — время показа кадра. В файле кадры лежат в порядке декодирования,
                  который из-за B-кадров отличается от порядка показа.
"""
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from . import config
from .ffmpeg_tools import (MediaInfo, ToolError, find_tool, format_time, run_ffmpeg,
                           run_tool, seek_margin, video_packets)

FAST, SMART, REENCODE = "fast", "smart", "reencode"

# Кодеки, для которых умеем "умную" нарезку: кодек источника -> энкодер
SMART_ENCODERS = {"h264": "libx264", "hevc": "libx265"}

# Что нормально кладётся в MP4
MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus", "flac", "alac"}
MP4_VIDEO = {"h264", "hevc", "av1", "mpeg4", "vp9", "mpeg2video"}
# Субтитры-картинки (Blu-ray/DVD) в MP4 положить нельзя
BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"}

# Запас для грубого перехода — см. seek_margin(): некоторые форматы (TS) переходят
# неточно, поэтому сначала прыгаем чуть раньше, а дальше ffmpeg точно докручивает.


@dataclass
class CutJob:
    info: MediaInfo
    start: float              # сек от начала файла (IN): кадр, видимый в этот момент, — первый
    end: float                # сек от начала файла (OUT): кадр, видимый в этот момент, — последний
    audio: list               # абсолютные номера аудиопотоков
    subs: list                # абсолютные номера потоков субтитров
    mode: str
    out_dir: Path
    out_name: str | None = None   # имя файла без расширения (None — по шаблону из config)
    container: str = "auto"       # "auto" | "mp4" | "mkv"


@dataclass
class CutResult:
    path: Path
    real_start: float
    real_end: float
    notes: list


# ------------------------------------------------------------------
#  Имя и формат результата
# ------------------------------------------------------------------

def choose_extension(info: MediaInfo, audio_idx, subs_idx, container="auto") -> str:
    if container in ("mkv", "mp4"):
        return "." + container
    if config.OUTPUT_CONTAINER in ("mkv", "mp4"):
        return "." + config.OUTPUT_CONTAINER
    if info.path.suffix.lower() in (".mp4", ".m4v", ".mov"):
        audio_ok = all(a.codec in MP4_AUDIO for a in info.audio if a.index in audio_idx)
        subs_ok = all(s.codec == "mov_text" for s in info.subs if s.index in subs_idx)
        video_ok = info.video is None or info.video.codec in MP4_VIDEO
        if audio_ok and subs_ok and video_ok:
            return ".mp4"
    return ".mkv"


def make_output_path(job: CutJob, ext=None) -> Path:
    ext = ext or choose_extension(job.info, job.audio, job.subs, job.container)
    name = job.out_name or config.FILENAME_TEMPLATE.format(
        name=job.info.path.stem,
        start=format_time(job.start, sep="-").replace(".", "_"),
        end=format_time(job.end, sep="-").replace(".", "_"))
    out = Path(job.out_dir) / (name + ext)
    n = 2
    while out.exists():
        out = Path(job.out_dir) / f"{name} ({n}){ext}"
        n += 1
    return out


# ------------------------------------------------------------------
#  Главная функция
# ------------------------------------------------------------------

def cut(job: CutJob, on_progress=None, log=print) -> CutResult:
    if job.end < job.start:
        raise ToolError("Конец отрезка должен быть позже начала")
    Path(job.out_dir).mkdir(parents=True, exist_ok=True)
    progress = on_progress or (lambda p: None)
    notes = []
    info = job.info
    ext = choose_extension(info, job.audio, job.subs, job.container)
    if ext == ".mp4":
        # Что в MP4 не помещается
        if job.mode == FAST and info.video and info.video.codec not in MP4_VIDEO:
            ext = ".mkv"
            notes.append(f"Видео {info.video.codec.upper()} нельзя положить в MP4 без "
                         f"перекодирования — сохранено в MKV.")
        bad_subs = [s for s in info.subs if s.index in job.subs and s.codec in BITMAP_SUBS]
        if bad_subs:
            job = replace(job, subs=[i for i in job.subs if i not in {s.index for s in bad_subs}])
            notes.append("Субтитры-картинки (Blu-ray/DVD) в MP4 не помещаются — пропущены.")
        bad_audio = [a for a in info.audio if a.index in job.audio and a.codec not in MP4_AUDIO]
        if bad_audio:
            notes.append("Звук " + ", ".join(sorted({a.codec.upper() for a in bad_audio})) +
                         " не поддерживается в MP4 — перекодирован в AAC 320 кбит/с.")
    out = make_output_path(job, ext)

    if job.info.video is None:
        # Только звук
        _write_aux(job, job.start, job.end, out)
        return CutResult(out, job.start, job.end, notes)

    mode = job.mode
    if mode == SMART and job.info.video.codec not in SMART_ENCODERS:
        notes.append(f"Точная нарезка без перекодирования для {job.info.video.codec.upper()} "
                     f"не поддерживается — отрезок перекодирован целиком.")
        mode = REENCODE

    tmp = Path(tempfile.mkdtemp(prefix=".cut_tmp_", dir=job.out_dir))
    try:
        if mode == REENCODE:
            return _cut_reencode(job, out, tmp, progress, log, notes)
        if mode == FAST:
            return _cut_fast(job, out, tmp, progress, log, notes)
        return _cut_smart(job, out, tmp, progress, log, notes)
    except BaseException:
        # ошибка или «Отмена» — недоделанный файл не оставляем
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------
#  Анализ кадров
# ------------------------------------------------------------------

class _Frames:
    """Ищет нужные кадры около начала и конца отрезка."""

    def __init__(self, info: MediaInfo):
        self.info = info
        self.fd = 1.0 / info.fps
        self.eps = self.fd / 4

    def around(self, t_from, t_to):
        return video_packets(self.info, t_from, t_to)

    # Допуск на округление позиции плеера до миллисекунд
    TOL = 0.0015

    def start_frame(self, S):
        """Время кадра, который виден на экране в момент S."""
        pk = self.around(S - 5, S + 5)
        times = sorted(t for t, _ in pk)
        if not times:
            raise ToolError("Не удалось прочитать кадры около начала отрезка")
        before = [t for t in times if t <= S + self.TOL]
        return (before[-1] if before else times[0]), pk

    def end_frame(self, E):
        """
        Кадр, видимый в момент E, входит в отрезок (последний).
        Возвращает время, где отрезок кончается = время следующего кадра.
        """
        pk = self.around(E - 5, E + 3)
        times = sorted(t for t, _ in pk)
        inside = [t for t in times if t <= E + self.TOL]
        if not inside:
            return E
        last = inside[-1]
        after = [t for t in times if t > last + self.eps]
        return after[0] if after else last + self.fd

    def first_key_at_or_after(self, t, limit):
        """Первый ключевой кадр с временем >= t (ищем не дальше limit)."""
        window = 15.0
        while True:
            hi = min(limit, t + window)
            keys = sorted(x for x, k in self.around(t - 1, hi + 1) if k and x >= t - self.eps)
            if keys:
                return keys[0]
            if hi >= limit:
                return None
            window *= 4

    def last_key_before(self, t, limit):
        """Последний ключевой кадр с временем <= t (ищем не раньше limit)."""
        window = 15.0
        while True:
            lo = max(limit, t - window)
            keys = sorted(x for x, k in self.around(lo - 1, t + 1) if k and x <= t + self.eps)
            if keys:
                return keys[-1]
            if lo <= limit:
                return None
            window *= 4

    def copy_end(self, L):
        """
        Где должен кончиться скопированный кусок, если дальше идёт ключевой кадр L.
        В open-GOP (часто в HEVC) после L в файле лежат "ведущие" кадры, которые
        показываются РАНЬШЕ L, но ссылаются на L. Их нельзя скопировать без L,
        поэтому копию обрываем перед ними, а их перекодируем в хвосте.
        """
        pk = self.around(L - 2, L + 3)
        end = L
        seen_key = False
        for t, k in pk:  # порядок декодирования
            if k and abs(t - L) < self.eps:
                seen_key = True
                continue
            if seen_key:
                if k:
                    break
                if t < L - self.eps:
                    end = min(end, t)
        return end

# ------------------------------------------------------------------
#  Отдельные шаги (каждый — один запуск ffmpeg)
# ------------------------------------------------------------------

def _margins(info):
    """
    Запасы для грубого перехода, от быстрого к надёжному. None — читать с начала файла.
    Некоторые файлы (особенно TS с почти статичной картинкой) перематываются
    очень неточно, поэтому результат каждого шага проверяется, и при неудаче
    шаг повторяется с бо́льшим запасом.
    """
    return [seek_margin(info), 30.0, None]


def _count_packets(path: Path, stream="v:0") -> int:
    try:
        proc = run_tool([find_tool("ffprobe"), "-v", "error", "-select_streams", stream,
                         "-count_packets", "-show_entries", "stream=nb_read_packets",
                         "-of", "csv=p=0", str(path)])
        return int((proc.stdout.strip().splitlines() or ["0"])[0].strip(",") or 0)
    except (ToolError, ValueError):
        return 0


def _duration(path: Path) -> float:
    try:
        proc = run_tool([find_tool("ffprobe"), "-v", "error", "-show_entries",
                         "format=duration", "-of", "csv=p=0", str(path)])
        return float(proc.stdout.strip() or 0)
    except (ToolError, ValueError):
        return 0.0


def _with_retries(info, a, run_once, is_complete, what):
    """Выполнить шаг; если результат неполный (проскочили при перемотке) — повторить."""
    tried = set()
    margins = _margins(info)
    for n, margin in enumerate(margins):
        coarse = 0.0 if margin is None else max(0.0, a - margin)
        if coarse in tried:
            continue
        tried.add(coarse)
        run_once(coarse)
        last = n == len(margins) - 1 or coarse == 0.0
        if is_complete() or last:
            return
    raise ToolError(f"Не удалось точно перейти к нужному месту ({what})")


def _seek_args(t, coarse):
    """Двухступенчатый переход: грубо до -i, точно после -i."""
    return ["-ss", f"{coarse:.6f}"], ["-ss", f"{t - coarse:.6f}"]


def _encode_segment(job, a, b, out_ts, log, progress=None, vargs=None):
    """
    Перекодировать кадры с временем показа в [a, b).
    -copyts + фильтр trim отбирают кадры по их настоящему времени показа —
    это надёжнее, чем -ss (у TS-файлов -ss после перехода может ошибаться на пару кадров).
    """
    info = job.info
    fd = 1.0 / info.fps
    start_abs = a + info.start_time - fd / 4
    end_abs = b + info.start_time - fd / 4
    if vargs is None:
        vargs = _video_encode_args(job, SMART_ENCODERS[info.video.codec],
                                   config.SMART_CRF, config.SMART_PRESET)
    expected = int(round((b - a) * info.fps))

    def once(coarse):
        run_ffmpeg(["-ss", f"{coarse:.6f}", "-i", str(info.path), "-copyts",
                    "-map", f"0:{info.video.index}", "-an", "-sn", "-dn",
                    "-vf", f"trim=start={start_abs:.6f}:end={end_abs:.6f},setpts=PTS-STARTPTS",
                    "-to", f"{b + info.start_time + 1:.6f}",   # дальше читать файл незачем
                    *vargs, "-f", "mpegts", str(out_ts)],
                   duration=b - a, on_progress=progress, log=log)

    _with_retries(info, a, once, lambda: _count_packets(out_ts) >= expected - 1, "видео")


def _copy_segment(job, a, b, out_ts, log, progress=None, cut_end=True):
    """
    Скопировать кадры с временем показа в [a, b) без перекодирования.
    a должен быть ключевым кадром. Отбор идёт по времени показа (pts) прямо
    на уровне пакетов — так не попадают лишние кадры из-за B-кадров.
    """
    info = job.info
    st = info.start_time
    eps = 0.25 / info.fps
    lo = a + st - eps
    hi = b + st - eps
    drop = f"lt(pts*tb\\,{lo:.6f})"
    if cut_end:
        drop += f"+gte(pts*tb\\,{hi:.6f})"
    expected = int(round((b - a) * info.fps))

    def once(coarse):
        run_ffmpeg(["-ss", f"{coarse:.6f}", "-i", str(info.path), "-copyts",
                    "-map", f"0:{info.video.index}", "-an", "-sn", "-dn", "-c", "copy",
                    "-bsf:v", f"noise=drop='{drop}'",
                    "-to", f"{b + st + (1.0 if cut_end else 0.0):.6f}",
                    "-f", "mpegts", str(out_ts)],
                   duration=None, log=log)

    _with_retries(info, a, once, lambda: _count_packets(out_ts) >= expected - 2, "копия видео")
    if progress:
        progress(1.0)


def _write_aux(job, a, b, out_path):
    """Звук и субтитры отрезка [a, b) — копированием."""
    maps = []
    for i in job.audio + job.subs:
        maps += ["-map", f"0:{i}"]
    if not maps:
        return False
    sub_codec = ["-c:s", "copy"]
    if out_path.suffix == ".mkv" and any(
            s.codec == "mov_text" for s in job.info.subs if s.index in job.subs):
        sub_codec = ["-c:s", "srt"]

    def once(coarse):
        pre, post = _seek_args(a, coarse)
        run_ffmpeg([*pre, "-i", str(job.info.path), *post, "-t", f"{b - a:.6f}",
                    *maps, "-c:a", "copy", *sub_codec, "-map_chapters", "-1",
                    str(out_path)])

    # если звук короче отрезка не из-за перемотки, а сам по себе — последняя попытка примет его
    complete = (lambda: _duration(out_path) >= (b - a) - 0.25) if job.audio else (lambda: True)
    _with_retries(job.info, a, once, complete, "звук")
    return True


def _final_mux(job, segments, aux, out, log, progress, video_codec=None):
    """Склеить видеокуски и добавить звук/субтитры."""
    lst = segments[0][0].parent / "list.txt"
    lines = ["ffconcat version 1.0"]
    for path, dur in segments:
        p = str(path).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{p}'")
        if dur is not None:
            lines.append(f"duration {dur:.6f}")
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")

    total = sum(d or 0 for _, d in segments)
    args = ["-f", "concat", "-safe", "0", "-i", str(lst)]
    if aux:
        args += ["-i", str(aux)]
    args += ["-map", "0:v:0"]
    if aux:
        args += ["-map", "1"]
    args += ["-c", "copy"]
    if out.suffix == ".mp4":
        if job.subs:
            args += ["-c:s", "mov_text"]
        by_index = {a.index: a for a in job.info.audio}
        for j, idx in enumerate(job.audio):
            if by_index[idx].codec not in MP4_AUDIO:
                args += [f"-c:a:{j}", "aac", f"-b:a:{j}", "320k"]
    if out.suffix == ".mp4" and (video_codec or job.info.video.codec) in ("hevc", "libx265"):
        args += ["-tag:v", "hvc1"]
    args += ["-map_chapters", "-1"]
    if job.audio:
        args += ["-disposition:a", "0", "-disposition:a:0", "default"]
    if job.subs:
        args += ["-disposition:s", "0"]
    if out.suffix == ".mp4":
        args += ["-movflags", "+faststart"]
    run_ffmpeg(args + [str(out)], duration=total or None, on_progress=progress, log=log)


def _video_encode_args(job: CutJob, encoder: str, crf, preset):
    """Параметры энкодера, совпадающие с оригиналом (цвет, глубина и т.п.)."""
    v = job.info.video.raw
    args = ["-c:v", encoder, "-crf", str(crf), "-preset", preset]
    pix = v.get("pix_fmt")
    if pix:
        args += ["-pix_fmt", pix]
    for key, opt in (("color_range", "-color_range"), ("color_space", "-colorspace"),
                     ("color_transfer", "-color_trc"), ("color_primaries", "-color_primaries")):
        val = v.get(key)
        if val and val not in ("unknown", "reserved"):
            args += [opt, val]
    if encoder == "libx265":
        args += ["-x265-params", "log-level=error"]
    if encoder == "libx264" and v.get("field_order") in ("tt", "bb", "tb", "bt"):
        args += ["-flags", "+ildct+ilme"]
    return args


# ------------------------------------------------------------------
#  Режимы
# ------------------------------------------------------------------

def _cut_smart(job, out, tmp, progress, log, notes):
    fr = _Frames(job.info)
    S0, _ = fr.start_frame(job.start)
    E1 = fr.end_frame(job.end)
    if E1 <= S0:
        raise ToolError("Отрезок слишком короткий")
    progress(0.02)

    K = fr.first_key_at_or_after(S0, E1)          # конец части A
    L = fr.last_key_before(E1, S0)                 # начало хвоста C
    B_end = fr.copy_end(L) if L is not None else None

    segments = []   # [(файл, длительность)]
    if K is None or L is None or K >= (B_end or 0) - fr.eps:
        # В отрезке нет "середины", которую можно скопировать — он короткий
        notes.append("Отрезок короче расстояния между ключевыми кадрами — перекодирован целиком.")
        seg = tmp / "c.ts"
        _encode_segment(job, S0, E1, seg, log, lambda p: progress(0.05 + 0.6 * p))
        segments.append((seg, E1 - S0))
    else:
        log(f"A: {S0:.3f}-{K:.3f}  B(копия): {K:.3f}-{B_end:.3f}  C: {B_end:.3f}-{E1:.3f}")
        if K - S0 > fr.eps:
            seg = tmp / "a.ts"
            _encode_segment(job, S0, K, seg, log)
            segments.append((seg, K - S0))
        progress(0.15)
        seg = tmp / "b.ts"
        _copy_segment(job, K, B_end, seg, log)
        segments.append((seg, B_end - K))
        progress(0.5)
        if E1 - B_end > fr.eps:
            seg = tmp / "c.ts"
            _encode_segment(job, B_end, E1, seg, log,
                            lambda p: progress(0.5 + 0.25 * p))
            segments.append((seg, E1 - B_end))
        reenc = (K - S0) + (E1 - B_end)
        log(f"Перекодировано {reenc:.2f} с из {E1 - S0:.2f} с, остальное скопировано без изменений")

    aux = tmp / "aux.mkv"
    has_aux = _write_aux(job, S0, E1, aux)
    progress(0.8)
    _final_mux(job, segments, aux if has_aux else None, out, log,
               lambda p: progress(0.8 + 0.2 * p))
    progress(1.0)
    return CutResult(out, S0, E1, notes)


def _cut_fast(job, out, tmp, progress, log, notes):
    fr = _Frames(job.info)
    S0, _ = fr.start_frame(job.start)
    E1 = fr.end_frame(job.end)
    K = fr.last_key_before(S0, 0.0)
    if K is None:
        K = 0.0
    if K < S0 - fr.eps:
        notes.append(f"Начало сдвинуто к ключевому кадру: {format_time(K)} "
                     f"(на {S0 - K:.2f} с раньше)")
    seg = tmp / "v.ts"
    # Конец по ключевым кадрам не обрезаем, чтобы последние кадры не сломались
    _copy_segment(job, K, E1, seg, log, cut_end=False)
    progress(0.5)
    aux = tmp / "aux.mkv"
    has_aux = _write_aux(job, K, E1, aux)
    _final_mux(job, [(seg, None)], aux if has_aux else None, out, log,
               lambda p: progress(0.5 + 0.5 * p))
    return CutResult(out, K, E1, notes)


def _cut_reencode(job, out, tmp, progress, log, notes):
    info = job.info
    fr = _Frames(info)
    S0, _ = fr.start_frame(job.start)
    E1 = fr.end_frame(job.end)
    enc = config.REENCODE_CODEC
    vargs = _video_encode_args(job, enc, config.REENCODE_CRF, config.REENCODE_PRESET)
    # H.264 держим в 8 бит (так он играет везде), если источник не 10-битный
    pix = info.video.raw.get("pix_fmt", "")
    if enc == "libx264" and "-pix_fmt" in vargs and "10" not in pix and "12" not in pix:
        vargs[vargs.index("-pix_fmt") + 1] = "yuv420p"
    seg = tmp / "v.ts"
    _encode_segment(job, S0, E1, seg, log,
                    lambda p: progress(0.9 * p), vargs=vargs)
    aux = tmp / "aux.mkv"
    has_aux = _write_aux(job, S0, E1, aux)
    _final_mux(job, [(seg, E1 - S0)], aux if has_aux else None, out, log,
               lambda p: progress(0.9 + 0.1 * p), video_codec=enc)
    return CutResult(out, S0, E1, notes)

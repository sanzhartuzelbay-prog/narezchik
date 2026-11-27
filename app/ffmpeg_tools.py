"""
Работа с ffmpeg/ffprobe: поиск программ, запуск, чтение информации о файле.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

# FROZEN — программа запущена из собранного Нарезчик.exe (установщик), а не из исходников.
# Тогда bin, VERSION и иконка лежат в папке, которую распаковал PyInstaller.
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parent.parent

# На Windows не показывать чёрное окно консоли при запуске ffmpeg
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class ToolError(Exception):
    """Ошибка при запуске ffmpeg/ffprobe. В details лежит хвост лога."""

    def __init__(self, message, details=""):
        super().__init__(message)
        self.details = details


class Cancelled(ToolError):
    """Пользователь нажал «Отмена»."""

    def __init__(self):
        super().__init__("Отменено")


# Кнопка «Отмена»: когда флаг поднят, запущенный ffmpeg/ffprobe останавливается
CANCEL = threading.Event()


def check_cancel():
    if CANCEL.is_set():
        raise Cancelled()


def find_tool(name: str) -> str:
    """Ищет ffmpeg/ffprobe: сначала в папке bin рядом с программой, потом в PATH."""
    exe = name + (".exe" if os.name == "nt" else "")
    local = APP_DIR / "bin" / exe
    if local.exists():
        return str(local)
    found = shutil.which(name)
    if found:
        return found
    raise ToolError(f"Не найден {exe}. Запустите run.bat (он скачает ffmpeg) "
                    f"или положите {exe} в папку bin.")


def run_tool(args, check=True, binary=False) -> subprocess.CompletedProcess:
    """Запускает команду и ждёт окончания. binary=True — stdout/stderr как bytes."""
    check_cancel()
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=_NO_WINDOW)
    while True:
        try:
            out, err_b = p.communicate(timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            if CANCEL.is_set():
                p.kill()
                p.communicate()
                raise Cancelled()
    err = err_b.decode("utf-8", "replace")
    proc = subprocess.CompletedProcess(args, p.returncode,
                                       out if binary else out.decode("utf-8", "replace"),
                                       err_b if binary else err)
    if check and proc.returncode != 0:
        raise ToolError(f"Команда завершилась с ошибкой: {Path(args[0]).name}",
                        _tail(err) + "\n\n" + _cmdline(args))
    return proc


_TIME_RE = re.compile(r"time=(-?\d+):(\d+):(\d+(?:\.\d+)?)")


def run_ffmpeg(args, duration=None, on_progress=None, log=None):
    """
    Запускает ffmpeg и по ходу сообщает прогресс (0..1) через on_progress.
    args — аргументы БЕЗ самого ffmpeg.
    """
    check_cancel()
    cmd = [find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-y"] + list(args)
    if log:
        log(_cmdline(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=_NO_WINDOW, bufsize=1)
    lines = []
    buf = ""
    while True:
        chunk = proc.stderr.read(256)
        if not chunk:
            break
        if CANCEL.is_set():
            proc.kill()
            proc.wait()
            raise Cancelled()
        buf += chunk
        # ffmpeg пишет прогресс через \r, поэтому делим и по \r, и по \n
        parts = re.split(r"[\r\n]", buf)
        buf = parts.pop()
        for line in parts:
            if not line.strip():
                continue
            lines.append(line)
            if len(lines) > 400:
                del lines[:200]
            m = _TIME_RE.search(line)
            if m and duration and on_progress:
                t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                on_progress(max(0.0, min(1.0, t / duration)))
    proc.wait()
    if buf.strip():
        lines.append(buf)
    if proc.returncode != 0:
        raise ToolError("ffmpeg завершился с ошибкой",
                        "\n".join(lines[-40:]) + "\n\n" + _cmdline(cmd))
    return "\n".join(lines)


def _tail(text, n=40):
    return "\n".join(text.strip().splitlines()[-n:])


def _cmdline(args):
    return " ".join(f'"{a}"' if (" " in str(a) or not a) else str(a) for a in args)


# ------------------------------------------------------------------
#  Информация о файле
# ------------------------------------------------------------------

@dataclass
class Stream:
    index: int          # абсолютный номер потока в файле (для -map 0:index)
    kind: str           # "video" / "audio" / "subtitle"
    codec: str
    language: str = ""
    title: str = ""
    channels: int = 0
    default: bool = False
    raw: dict = field(default_factory=dict)

    def label(self, number: int) -> str:
        parts = [f"{number}."]
        if self.language and self.language != "und":
            parts.append(LANG_NAMES.get(self.language, self.language))
        parts.append(self.codec.upper())
        if self.channels:
            parts.append(CHANNELS.get(self.channels, f"{self.channels}ch"))
        if self.title:
            parts.append(f"«{self.title}»")
        if self.default:
            parts.append("(по умолч.)")
        return " ".join(parts)


@dataclass
class MediaInfo:
    path: Path
    duration: float
    start_time: float     # время первого кадра в файле (в TS-файлах бывает не 0)
    format_name: str
    video: Stream | None
    audio: list
    subs: list
    fps: float = 25.0
    width: int = 0
    height: int = 0

    def video_summary(self) -> str:
        if not self.video:
            return "Видео: нет"
        v = self.video.raw
        pix = v.get("pix_fmt", "")
        bit = " 10-bit" if "10" in pix else ""
        return (f"Видео: {self.video.codec.upper()}{bit} {self.width}×{self.height} "
                f"{self.fps:.3f} к/с · {format_time(self.duration)}")


LANG_NAMES = {"rus": "Русский", "eng": "English", "ukr": "Українська", "kaz": "Қазақша",
              "jpn": "日本語", "fre": "Français", "fra": "Français", "ger": "Deutsch",
              "deu": "Deutsch", "spa": "Español", "ita": "Italiano", "kor": "한국어",
              "chi": "中文", "zho": "中文", "tur": "Türkçe"}
CHANNELS = {1: "моно", 2: "стерео", 6: "5.1", 8: "7.1"}


def _parse_rate(rate: str) -> float:
    try:
        num, den = rate.split("/")
        return float(num) / float(den) if float(den) else 0.0
    except Exception:
        return 0.0


def probe(path) -> MediaInfo:
    """Читает дорожки, длительность и т.д. через ffprobe."""
    path = Path(path)
    proc = run_tool([find_tool("ffprobe"), "-v", "error", "-show_format", "-show_streams",
                     "-of", "json", str(path)])
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format", {})
    video, audio, subs = None, [], []
    for s in data.get("streams", []):
        kind = s.get("codec_type")
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        st = Stream(index=int(s["index"]), kind=kind, codec=s.get("codec_name", "?"),
                    language=tags.get("language", ""), title=tags.get("title", ""),
                    channels=int(s.get("channels") or 0), default=bool(disp.get("default")),
                    raw=s)
        if kind == "video":
            # обложки (attached_pic) — это не видео
            if disp.get("attached_pic"):
                continue
            if video is None:
                video = st
        elif kind == "audio":
            audio.append(st)
        elif kind == "subtitle":
            subs.append(st)

    if video is None and not audio:
        raise ToolError("В файле нет видео и звука", path.name)

    fps = 25.0
    width = height = 0
    if video:
        fps = (_parse_rate(video.raw.get("avg_frame_rate", ""))
               or _parse_rate(video.raw.get("r_frame_rate", "")) or 25.0)
        if fps > 240:  # иногда ffprobe выдаёт мусор
            fps = _parse_rate(video.raw.get("r_frame_rate", "")) or 25.0
        width = int(video.raw.get("width") or 0)
        height = int(video.raw.get("height") or 0)

    duration = float(fmt.get("duration") or 0)
    if not duration and video:
        duration = float(video.raw.get("duration") or 0)

    return MediaInfo(path=path, duration=duration,
                     start_time=float(fmt.get("start_time") or 0),
                     format_name=fmt.get("format_name", ""), video=video, audio=audio,
                     subs=subs, fps=fps, width=width, height=height)


def seek_margin(info: MediaInfo) -> float:
    """
    Насколько раньше нужного места делать грубый переход (сек).
    MP4/MKV переходят точно к ключевому кадру — хватает 1 с.
    TS, AVI, MPG переходят неточно (могут проскочить дальше) — нужен запас.
    """
    name = info.format_name or ""
    if any(k in name for k in ("mpegts", "avi", "mpeg", "mpegps", "vob", "flv", "asf")):
        return 5.0
    return 1.0


def video_packets(info: MediaInfo, t_from: float, t_to: float):
    """
    Кадры видео в интервале примерно [t_from, t_to] (время от начала файла, сек).
    Возвращает [(время_показа, ключевой_ли), ...] В ПОРЯДКЕ ДЕКОДИРОВАНИЯ
    (порядок нужен, чтобы находить "ведущие" кадры open-GOP).
    """
    st = info.start_time
    a = max(0.0, t_from) + st
    b = max(a + 0.1, t_to + st)
    proc = run_tool([find_tool("ffprobe"), "-v", "error",
                     "-select_streams", str(info.video.index),
                     # конец интервала — абсолютный: "%+длина" считается от места, куда реально
                     # перескочил ffprobe (ключевой кадр), а не от запрошенного времени
                     "-read_intervals", f"{a:.6f}%{b:.6f}",
                     "-show_entries", "packet=pts_time,dts_time,flags",
                     "-of", "json", str(info.path)])
    result = []
    for p in json.loads(proc.stdout or "{}").get("packets", []):
        t = p.get("pts_time", p.get("dts_time"))
        if t in (None, "N/A"):
            t = p.get("dts_time")
        if t in (None, "N/A"):
            continue
        result.append((float(t) - st, "K" in p.get("flags", "")))
    return result


def format_time(seconds: float, sep=":") -> str:
    """1234.5 -> 00:20:34.500"""
    if seconds < 0:
        seconds = 0
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}{sep}{m:02d}{sep}{s:02d}.{ms:03d}"


def parse_time(text: str) -> float:
    """'1:02:03.5' / '62:03' / '3723.5' -> секунды. Бросает ValueError."""
    text = text.strip().replace(",", ".")
    if not text:
        raise ValueError("пусто")
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(text)
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total

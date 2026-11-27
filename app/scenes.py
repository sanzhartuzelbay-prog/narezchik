"""
ПОИСК СКЛЕЕК (смен планов) — аналог Scene Edit Detection в After Effects.

Как работает:
  1. ffmpeg декодирует нужный кусок фильма в крошечные серые кадры 64×36.
  2. Для каждой пары соседних кадров считается, насколько они отличаются.
  3. Склейка — резкий скачок, который заметно сильнее обычного движения вокруг
     (так быстрая камера и тряска не дают ложных склеек).
  4. Вспышки (молния, фотовспышка) отсеиваются: если через пару кадров картинка
     вернулась к прежней — это не склейка.

Время склейки = время ПЕРВОГО кадра нового плана (в шкале движка нарезки).

find_shot() — перенос логики findShot из скрипта ScenePack: от отметки ищем
ближайшую склейку слева и справа, постепенно расширяя окно поиска.
"""
import re

from . import config
from .ffmpeg_tools import MediaInfo, find_tool, run_tool, seek_margin

SMALL_W, SMALL_H = 64, 36
_PTS_RE = re.compile(r"pts_time:\s*(-?[\d.]+)")


def decode_small(info: MediaInfo, a: float, b: float):
    """Кадры с временем в [a, b): [(время, bytes 64×36 серый), ...]."""
    a = max(0.0, a)
    fd = 1.0 / info.fps
    frames = []
    # если ffmpeg при перемотке проскочил дальше (бывает в TS) — повторяем с запасом
    for margin in (seek_margin(info), 30.0, None):
        coarse = 0.0 if margin is None else max(0.0, a - margin)
        frames = _decode_small_once(info, a, b, coarse)
        if (frames and frames[0][0] <= a + 2 * fd) or coarse == 0.0:
            break
    return frames


def _decode_small_once(info, a, b, coarse):
    st = info.start_time
    proc = run_tool([find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "info",
                     "-hwaccel", "auto", "-skip_loop_filter", "all",
                     "-ss", f"{coarse:.6f}", "-i", str(info.path), "-copyts",
                     "-map", f"0:{info.video.index}", "-an", "-sn", "-dn",
                     "-vf", (f"trim=start={a + st:.6f}:end={b + st:.6f},"
                             f"scale={SMALL_W}:{SMALL_H}:flags=area,format=gray,showinfo"),
                     "-to", f"{b + st + 1:.6f}",
                     "-f", "rawvideo", "-"], binary=True)
    data = proc.stdout
    size = SMALL_W * SMALL_H
    times = [float(m.group(1)) - st for m in _PTS_RE.finditer(
        proc.stderr.decode("utf-8", "replace"))]
    # showinfo может напечатать лишние строки — берём столько времён, сколько кадров
    n = len(data) // size
    times = times[-n:] if len(times) >= n else times + [None] * (n - len(times))
    return [(times[i], data[i * size:(i + 1) * size]) for i in range(n) if times[i] is not None]


def _diff(x: bytes, y: bytes) -> float:
    return sum(abs(p - q) for p, q in zip(x, y)) / len(x)


def detect_cuts(info: MediaInfo, a: float, b: float, pad: float = 0.75):
    """Склейки с временем в [a, b). pad — запас по краям для контекста."""
    frames = decode_small(info, a - pad, b + pad)
    if len(frames) < 3:
        return []
    fps = info.fps
    d = [0.0] + [_diff(frames[i - 1][1], frames[i][1]) for i in range(1, len(frames))]
    sens = max(0.1, float(getattr(config, "SCENE_SENSITIVITY", 1.0)))
    abs_min = 10.0 / sens          # минимальная сила скачка (0..255)
    ratio = 2.5 / sens ** 0.5      # во сколько раз сильнее движения вокруг
    w = max(2, int(round(fps * 0.5)))
    flash = max(1, int(round(fps * 0.25)))

    cuts = []
    i = 1
    while i < len(frames):
        t = frames[i][0]
        if d[i] < abs_min:
            i += 1
            continue
        # движение вокруг (без самого скачка и его соседей)
        around = [d[k] for k in range(max(1, i - w), min(len(d), i + w + 1)) if abs(k - i) > 1]
        around.sort()
        typical = around[len(around) // 2] if around else 0.0
        if d[i] < ratio * max(typical, 1.0):
            i += 1
            continue
        # вспышка? — через 1..flash кадров картинка вернулась к той, что была до скачка
        before = frames[i - 1][1]
        is_flash = False
        for k in range(i + 1, min(len(frames), i + flash + 1)):
            if _diff(before, frames[k][1]) < abs_min * 0.6:
                is_flash = True
                i = k + 1
                break
        if is_flash:
            continue
        if a - 1e-6 <= t < b and t > 1e-6:
            cuts.append(t)
        i += 1
    return cuts


class CutScanner:
    """Кэширует уже просмотренные участки, чтобы не декодировать их дважды."""

    def __init__(self, info: MediaInfo):
        self.info = info
        self.spans = []   # [(a, b, [склейки])] — отсортировано

    def scan(self, a, b):
        cuts = []
        cursor = a
        while cursor < b - 1e-6:
            span = next((s for s in self.spans if s[0] <= cursor + 1e-6 < s[1]), None)
            if span is None:
                nxt = min((s[0] for s in self.spans if s[0] > cursor), default=b)
                end = min(nxt, b)
                span = (cursor, end, detect_cuts(self.info, cursor, end))
                self.spans.append(span)
                self.spans.sort()
            cuts += [c for c in span[2] if a - 1e-6 <= c < b]
            cursor = span[1]
        return sorted(set(cuts))


def find_shot(scanner: CutScanner, pick: float, limit: float):
    """
    План вокруг отметки pick: (начало, конец) — конец не входит (это первый кадр
    следующего плана). None — если склейку не нашли в пределах limit секунд.
    """
    duration = scanner.info.duration
    earliest = max(0.0, pick - limit)
    latest = min(duration, pick + limit)
    initial, chunk, max_chunk = 3.0, 10.0, 24.0

    first = max(earliest, pick - initial)
    end = min(latest, pick + initial)
    cuts = scanner.scan(first, end)
    left = right = None
    for c in cuts:
        if c > pick + 1e-6:
            right = c
            break
        left = c

    step = chunk
    while left is None and first > earliest + 1e-6:
        nf = max(earliest, first - step)
        found = scanner.scan(nf, first)
        first = nf
        step = min(step * 2, max_chunk)
        if found:
            left = found[-1]
    if left is None:
        if first > 1e-6:
            return None
        left = 0.0

    step = chunk
    while right is None and end < latest - 1e-6:
        ne = min(latest, end + step)
        found = scanner.scan(end, ne)
        end = ne
        step = min(step * 2, max_chunk)
        if found:
            right = found[0]
    if right is None:
        if end < duration - 1e-3:
            return None
        right = duration
    return left, right

"""
СЦЕНПАК — перенос логики скрипта ScenePack для After Effects:
  отметки кадров → поиск склеек вокруг них → список планов → экспорт файлами «Имя N».

Отметки и планы каждого фильма сохраняются в отдельный файл проекта,
поэтому работу можно продолжить после перезапуска программы.
"""
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .ffmpeg_tools import check_cancel
from .scenes import CutScanner, find_shot


@dataclass
class Shot:
    start: float      # первый кадр плана (сек)
    end: float        # первый кадр СЛЕДУЮЩЕГО плана (сек) — в план не входит
    name: str

    @property
    def length(self):
        return self.end - self.start


@dataclass
class Project:
    film: str = ""
    marks: list = field(default_factory=list)    # времена отметок
    shots: list = field(default_factory=list)    # [Shot]
    export_name: str = ""
    export_dir: str = ""

    # ---------- хранение ----------
    @staticmethod
    def _dir() -> Path:
        if sys.platform == "win32":
            base = Path(os.environ.get("APPDATA", Path.home()))
        else:
            base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        d = base / "Нарезчик" / "projects"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @classmethod
    def _file_for(cls, film: Path) -> Path:
        try:
            size = film.stat().st_size
        except OSError:
            size = 0
        key = hashlib.sha1(f"{str(film).lower()}|{size}".encode("utf-8")).hexdigest()[:16]
        return cls._dir() / f"{key}.json"

    @classmethod
    def load(cls, film: Path) -> "Project":
        path = cls._file_for(film)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(film=str(film), marks=[float(t) for t in data.get("marks", [])],
                       shots=[Shot(**s) for s in data.get("shots", [])],
                       export_name=data.get("export_name", ""),
                       export_dir=data.get("export_dir", ""))
        except (OSError, ValueError, TypeError):
            return cls(film=str(film))

    def save(self):
        if not self.film:
            return
        data = asdict(self)
        try:
            self._file_for(Path(self.film)).write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    # ---------- отметки ----------
    def add_mark(self, t: float, fps: float) -> str:
        fd = 1.0 / fps
        for m in self.marks:
            if abs(m - t) < fd * 0.5:
                return "Этот момент уже отмечен."
        self.marks.append(t)
        self.marks.sort()
        n = self.marks.index(t) + 1
        return f"Отметка {n:02d} · кадр {int(round(t * fps))}."

    def covered(self, t: float) -> bool:
        return any(s.start - 1e-4 <= t < s.end - 1e-4 for s in self.shots)

    # ---------- планы ----------
    def next_shot_number(self) -> int:
        n = 0
        for s in self.shots:
            m = re.match(r"^План (\d+)$", s.name)
            if m:
                n = max(n, int(m.group(1)))
        return n + 1


def build_shots(info, project: Project, limit: float, on_status=None):
    """
    «Собрать планы»: для каждой отметки ищем склейки вокруг неё (не дальше limit сек)
    и добавляем план в конец сценпака. Отметки внутри уже собранных планов пропускаются.
    Использованные отметки удаляются, ненайденные — остаются.
    Возвращает (добавлено_планов, [ненайденные отметки]).
    """
    picks = sorted(project.marks)
    scanner = CutScanner(info)
    added, unresolved = [], []
    last_end = 0.0
    number = project.next_shot_number()
    for i, pick in enumerate(picks):
        if pick < last_end - 1e-4 or project.covered(pick) or \
                any(s.start - 1e-4 <= pick < s.end - 1e-4 for s in added):
            continue
        check_cancel()
        if on_status:
            on_status(f"Поиск склеек: отметка {i + 1} из {len(picks)}…")
        shot = find_shot(scanner, pick, limit)
        if shot is None:
            unresolved.append(pick)
            continue
        added.append(Shot(start=shot[0], end=shot[1], name=f"План {number:02d}"))
        number += 1
        last_end = shot[1]
    project.shots.extend(added)
    project.marks = unresolved[:]
    project.save()
    return len(added), unresolved


def next_file_number(folder: Path, base: str) -> int:
    """Следующий номер для файлов «base N.*» в папке (как nextNumber в скрипте)."""
    pattern = re.compile("^" + re.escape(base) + r" (\d+)(?:\..*)?$", re.IGNORECASE)
    n = 0
    try:
        for p in Path(folder).iterdir():
            m = pattern.match(p.name)
            if m:
                n = max(n, int(m.group(1)))
    except OSError:
        pass
    return n + 1


INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

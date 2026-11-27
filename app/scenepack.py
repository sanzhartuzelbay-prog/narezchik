"""
СЦЕНПАК — перенос логики скрипта ScenePack для After Effects:
  отметки кадров → поиск склеек вокруг них → список планов → экспорт файлами «Имя N».

У одного фильма может быть несколько сценпаков (например, по персонажам): у каждого
свои отметки, планы и имя файлов. Всё сохраняется в файл проекта фильма,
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
class Pack:
    """Один сценпак: например, все планы одного персонажа."""
    name: str = "Сценпак 1"
    marks: list = field(default_factory=list)    # времена отметок
    shots: list = field(default_factory=list)    # [Shot]
    export_name: str = ""                        # имя файлов: «Имя 1.mp4, Имя 2.mp4…»
    export_dir: str = ""

    @staticmethod
    def from_dict(d: dict) -> "Pack":
        return Pack(name=str(d.get("name") or "Сценпак 1"),
                    marks=[float(t) for t in d.get("marks", [])],
                    shots=[Shot(**s) for s in d.get("shots", [])],
                    export_name=d.get("export_name", ""), export_dir=d.get("export_dir", ""))


class Project:
    """
    Работа с одним фильмом: несколько сценпаков (персонажей), один из них — текущий.
    marks / shots / export_name / export_dir — это поля ТЕКУЩЕГО сценпака.
    """

    def __init__(self, film: str = "", packs=None, current: int = 0,
                 in_t=None, out_t=None, position=0.0):
        self.film = film
        self.packs = packs or [Pack()]
        self.current = max(0, min(current, len(self.packs) - 1))
        # где остановились в прошлый раз: отрезок [ ] и место плейхеда
        self.in_t, self.out_t, self.position = in_t, out_t, position

    @property
    def pack(self) -> Pack:
        return self.packs[self.current]

    marks = property(lambda self: self.pack.marks,
                     lambda self, v: setattr(self.pack, "marks", v))
    shots = property(lambda self: self.pack.shots,
                     lambda self, v: setattr(self.pack, "shots", v))
    export_name = property(lambda self: self.pack.export_name,
                           lambda self, v: setattr(self.pack, "export_name", v))
    export_dir = property(lambda self: self.pack.export_dir,
                          lambda self, v: setattr(self.pack, "export_dir", v))

    # ---------- сценпаки ----------
    def free_name(self, base="Сценпак") -> str:
        names = {p.name for p in self.packs}
        n = len(self.packs) + 1
        while f"{base} {n}" in names:
            n += 1
        return f"{base} {n}"

    def add_pack(self, name: str) -> Pack:
        """Новый пустой сценпак; папка экспорта — как у текущего."""
        pack = Pack(name=name, export_dir=self.pack.export_dir)
        self.packs.append(pack)
        self.current = len(self.packs) - 1
        return pack

    def delete_pack(self, i: int):
        del self.packs[i]
        if not self.packs:
            self.packs = [Pack()]
        self.current = max(0, min(self.current, len(self.packs) - 1))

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
            if data.get("packs"):
                packs = [Pack.from_dict(p) for p in data["packs"]]
            else:   # проект старой версии — один сценпак
                packs = [Pack.from_dict(data)]
            num = lambda k: float(data[k]) if data.get(k) is not None else None  # noqa: E731
            return cls(film=str(film), packs=packs, current=int(data.get("current", 0)),
                       in_t=num("in_t"), out_t=num("out_t"), position=num("position") or 0.0)
        except (OSError, ValueError, TypeError, KeyError):
            return cls(film=str(film))

    def save(self):
        if not self.film:
            return
        data = {"film": self.film, "current": self.current,
                "in_t": self.in_t, "out_t": self.out_t, "position": self.position,
                "packs": [asdict(p) for p in self.packs],
                # для старых версий программы — поля текущего сценпака
                **{k: v for k, v in asdict(self.pack).items() if k != "name"}}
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

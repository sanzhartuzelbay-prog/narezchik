"""
Доступ к нарезке — без сервера и без регистрации.

Человек при первом запуске просто пишет ник (и ставит аватарку). Его узел в сети чата
имеет постоянный id (pid) — к нему и привязывается разрешение.

Владелец (автор программы) держит у себя секретный ключ Ed25519
(%APPDATA%\\Нарезчик\\chat\\owner_key.json, его нет ни в программе, ни на GitHub).
В программу вшит только открытый ключ OWNER_PUB, им любой узел проверяет подпись:

  grant — разрешение на нарезку для pid (cut=true/false, новее — главнее).

Разрешения расходятся по сети чата: каждый узел хранит и пересказывает их другим,
поэтому они доходят, даже когда компьютер владельца выключен.
"""
import json
import os
import time
from pathlib import Path

from . import ed25519

OWNER_PUB = bytes.fromhex("cff611bd0ac1a3f8f5d30eacd36c98df65c59a90324c6a60299a1fdd2f4120ca")
KEEP_OLD_USERS = True         # у кого программа стояла до этой версии — нарезка остаётся

DIR = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "chat"


def _canon(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


_verified = {}


def check(signed, kind=None):
    """Вернуть документ, если подпись владельца верна (и вид совпал), иначе None."""
    try:
        doc, sig = signed["d"], bytes.fromhex(signed["s"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(doc, dict) or (kind and doc.get("k") != kind):
        return None
    body = _canon(doc)
    key = signed["s"] + body.hex()        # кэш по подписи И содержимому — иначе подмена пройдёт
    ok = _verified.get(key)
    if ok is None:
        ok = ed25519.verify(OWNER_PUB, body, sig)
        if len(_verified) > 5000:
            _verified.clear()
        _verified[key] = ok
    return doc if ok else None


class Access:
    def __init__(self, pid):
        self.pid = pid
        DIR.mkdir(parents=True, exist_ok=True)
        self.path = DIR / "access.json"
        first = not self.path.exists()
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("grants", {})
        self.data.setdefault("users", {})
        if first:
            self.data["legacy"] = KEEP_OLD_USERS and _had_program_before()
            self.save()
        self.secret = None
        try:
            k = json.loads((DIR / "owner_key.json").read_text(encoding="utf-8"))
            s = bytes.fromhex(k["secret"])
            if ed25519.public_key(s) == OWNER_PUB:
                self.secret = s
        except (OSError, ValueError, KeyError):
            pass

    def save(self):
        try:
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    @property
    def is_owner(self):
        return self.secret is not None

    def has_cut(self, pid):
        g = check(self.data["grants"].get(str(pid)) or {}, "grant")
        return bool(g and g.get("cut"))

    def can_cut(self):
        return self.is_owner or bool(self.data.get("legacy")) or self.has_cut(self.pid)

    # ---------------------------------------------- приём подписанного
    def accept(self, signed):
        """Принять разрешение. True — что-то изменилось."""
        doc = check(signed, "grant")
        if doc is None:
            return False
        key = str(doc.get("pid"))
        old = check(self.data["grants"].get(key) or {}, "grant")
        if old and old.get("ts", 0) >= doc.get("ts", 0):
            return False
        self.data["grants"][key] = signed
        self.save()
        return True

    def shared_docs(self):
        return list(self.data["grants"].values())

    # ---------------------------------------------- только у владельца
    def make_grant(self, pid, cut):
        doc = {"k": "grant", "pid": str(pid), "cut": bool(cut), "ts": time.time()}
        g = {"d": doc, "s": ed25519.sign(self.secret, _canon(doc)).hex()}
        self.accept(g)
        return g

    def remember_user(self, pid, name):
        """Владелец запоминает, кого видел в сети, — чтобы выдавать доступ и когда человек не в сети."""
        u = self.data["users"].get(pid)
        if u is None or u.get("name") != name:
            self.data["users"][pid] = {"name": name, "seen": time.time()}
            self.save()


def _had_program_before():
    """Программа уже стояла: есть проекты фильмов или запомненный фильм."""
    base = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик"
    proj = base / "projects"
    try:
        if proj.is_dir() and any(proj.iterdir()):
            return True
    except OSError:
        pass
    try:
        from PySide6.QtCore import QSettings
        s = QSettings("Cutter", "Нарезчик")
        return bool(s.value("last_file", ""))
    except Exception:
        return False

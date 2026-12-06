"""
Сетевой узел чата Нарезчика: каждый компьютер — равноправный узел, без своего сервера.

Как узлы находят друг друга
  * Через Mainline DHT — ту же распределённую сеть, где торрент-клиенты ищут раздачи.
    Комната = «раздача» с infohash = sha1(ключ комнаты). Узел объявляет себя в ней
    (announce_peer, implied_port=1) и спрашивает, кто ещё там (get_peers).
  * В локальной сети и Radmin VPN — широковещательным «привет» на свой порт.
  * Обменом списками: каждый знакомый узел рассказывает о своих.

NAT
  DHT и чат идут через ОДИН UDP-сокет, поэтому DHT запоминает тот внешний порт, который
  роутер выдал именно этому сокету. Оба узла узнают адреса друг друга и одновременно
  шлют «привет» — у обычных домашних роутеров это пробивает проход (UDP hole punching).
  Если прямой связи нет, текст доходит через других участников: каждый узел пересылает
  новые сообщения всем своим соседям (голос и экран — только напрямую).

Шифрование
  Ключ комнаты — из кода комнаты. Тело пакета: XOR с потоком SHAKE-256(ключ, nonce),
  подпись — BLAKE2b с ключом. Без кода комнаты пакеты не прочитать и не подделать.

Модуль не зависит от Qt: события отдаются через обратные вызовы из сетевого потока.
"""
import hashlib
import json
import os
import random
import select
import socket
import struct
import threading
import time
from pathlib import Path

PORT = 47391                      # постоянный порт (для поиска в локальной сети)
LOBBY = "все нарезчики"           # общая комната
MAGIC = b"NZ"
VER = 1
T_CTRL, T_AUDIO, T_VIDEO = b"C", b"A", b"V"
MAX_TEXT = 900
BOOTSTRAP = [("router.bittorrent.com", 6881), ("dht.transmissionbt.com", 6881),
             ("router.utorrent.com", 6881), ("dht.libtorrent.org", 25401)]

DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "chat"


# ------------------------------------------------------------------ bencode
def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, (bytes, bytearray)):
        return b"%d:%s" % (len(x), bytes(x))
    if isinstance(x, (list, tuple)):
        return b"l" + b"".join(bencode(i) for i in x) + b"e"
    if isinstance(x, dict):
        out = []
        for k in sorted(x, key=lambda k: k.encode() if isinstance(k, str) else k):
            out.append(bencode(k) + bencode(x[k]))
        return b"d" + b"".join(out) + b"e"
    raise TypeError(type(x))


def bdecode(data):
    def dec(i):
        c = data[i:i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1:j]), j + 1
        if c == b"l":
            i, out = i + 1, []
            while data[i:i + 1] != b"e":
                v, i = dec(i)
                out.append(v)
            return out, i + 1
        if c == b"d":
            i, out = i + 1, {}
            while data[i:i + 1] != b"e":
                k, i = dec(i)
                v, i = dec(i)
                out[k] = v
            return out, i + 1
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    return dec(0)[0]


# ------------------------------------------------------------------ комната
class Room:
    def __init__(self, code):
        self.code = " ".join(code.strip().lower().split())
        key = hashlib.sha256(b"narezchik-room-v1:" + self.code.encode()).digest()
        self.tag = hashlib.blake2b(key, digest_size=8, person=b"nz-tag").digest()
        self.enc = hashlib.blake2b(key, digest_size=32, person=b"nz-enc").digest()
        self.mac = hashlib.blake2b(key, digest_size=32, person=b"nz-mac").digest()
        self.infohash = hashlib.sha1(b"narezchik-dht-v1" + key).digest()
        self.peers = {}           # peer_id -> dict(addr, name, voice, share, seen, direct)
        self.seen_msgs = {}       # id -> время (против повторной рассылки)
        self.history = []         # последние сообщения
        self.lookup = None
        self.next_lookup = 0.0
        self.next_announce = 0.0

    @property
    def tag_hex(self):
        return self.tag.hex()

    # пакет: MAGIC VER TYPE TAG(8) NONCE(8) BODY MAC(16)
    def seal(self, typ, body):
        nonce = os.urandom(8)
        hdr = MAGIC + bytes([VER]) + typ + self.tag + nonce
        ks = hashlib.shake_256(self.enc + nonce).digest(len(body))
        ct = (int.from_bytes(body, "little") ^ int.from_bytes(ks, "little")).to_bytes(len(body), "little")
        mac = hashlib.blake2b(hdr + ct, key=self.mac, digest_size=16).digest()
        return hdr + ct + mac

    def open(self, pkt):
        if len(pkt) < 36:
            return None
        hdr, ct, mac = pkt[:20], pkt[20:-16], pkt[-16:]
        if hashlib.blake2b(hdr + ct, key=self.mac, digest_size=16).digest() != mac:
            return None
        ks = hashlib.shake_256(self.enc + hdr[12:20]).digest(len(ct))
        return (int.from_bytes(ct, "little") ^ int.from_bytes(ks, "little")).to_bytes(len(ct), "little")


def _xor(a, b):
    return int.from_bytes(a, "big") ^ int.from_bytes(b, "big")


def _compact_nodes(blob):
    out = []
    for i in range(0, len(blob) - 25, 26):
        nid = blob[i:i + 20]
        ip = socket.inet_ntoa(blob[i + 20:i + 24])
        port = struct.unpack(">H", blob[i + 24:i + 26])[0]
        if port:
            out.append((nid, (ip, port)))
    return out


def _compact_peer(b):
    if len(b) != 6:
        return None
    return socket.inet_ntoa(b[:4]), struct.unpack(">H", b[4:])[0]


def _local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:   # адрес, через который идёт интернет
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return {ip for ip in ips if not ip.startswith("127.")}


def _is_private(ip):
    a, b = (int(x) for x in ip.split(".")[:2])
    return a == 10 or a == 26 or (a == 172 and 16 <= b < 32) or (a == 192 and b == 168) or a == 127 \
        or (a == 100 and 64 <= b < 128)


# ------------------------------------------------------------------ узел
class Node:
    """
    on_event(kind, room_code, data) — из сетевого потока:
      "msg"    data = сообщение {id, from, name, ts, text}
      "peers"  data = список участников
      "status" data = {dht, port, ...}
    on_audio(room_code, peer_id, seq, payload), on_video(room_code, peer_id, payload) — тоже.
    """

    def __init__(self, name="", on_event=None, on_audio=None, on_video=None):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.cfg_path = DATA_DIR / "settings.json"
        self.cfg = self._load_cfg()
        if name:
            self.cfg["name"] = name
        self.pid = self.cfg.setdefault("pid", os.urandom(6).hex())
        self.cfg.setdefault("name", os.environ.get("USERNAME", "Гость")[:24])
        self.cfg.setdefault("rooms", [LOBBY])
        self.on_event = on_event or (lambda *a: None)
        self.on_audio = on_audio or (lambda *a: None)
        self.on_video = on_video or (lambda *a: None)
        self.hello_extra = None       # () -> dict: что добавить в «привет» (паспорт)
        self.on_custom = None         # (room_code, msg, peer_id, is_new) — прочие сообщения
        self.lock = threading.RLock()
        self.rooms = {}               # tag -> Room
        self.voice_room = None        # tag комнаты, где включён голос
        self.share_room = None
        self.watching = {}            # tag -> {peer_id}, чьи экраны смотрим (можно несколько)
        self.share_label = ""         # «720p · 30» — подпись стрима для других
        self.watchers = set()         # (tag, peer_id) — кто смотрит наш экран
        self.muted = False
        self.sock = None
        self.port = 0
        self.running = False
        self.local_ips = set()
        # DHT
        self.nid = bytes.fromhex(self.cfg.setdefault("nid", os.urandom(20).hex()))
        self.nodes = {}               # addr -> (nid, last_seen)
        self.tx = {}                  # tid -> (callback, sent_at)
        self.tid = random.randrange(65536)
        self.bootstrap_addrs = []
        self.ext_addr = None          # наш внешний адрес (как видят DHT-узлы)
        for code in self.cfg["rooms"]:
            self._add_room(code)

    # ------------------------------------------------ настройки и история
    def _load_cfg(self):
        try:
            return json.loads(self.cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_cfg(self):
        try:
            self.cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    @property
    def name(self):
        return self.cfg.get("name") or "Гость"

    def set_name(self, name):
        name = " ".join((name or "").split())[:24]
        if name and name != self.cfg.get("name"):
            self.cfg["name"] = name
            self.save_cfg()
            self.broadcast_hello()

    def _hist_path(self, room):
        return DATA_DIR / f"{room.tag_hex}.jsonl"

    def _load_history(self, room):
        try:
            lines = self._hist_path(room).read_text(encoding="utf-8").splitlines()[-300:]
        except OSError:
            return
        for ln in lines:
            try:
                m = json.loads(ln)
            except ValueError:
                continue
            room.history.append(m)
            room.seen_msgs[m["id"]] = m.get("ts", 0)

    def _append_history(self, room, m):
        room.history.append(m)
        if len(room.history) > 300:
            del room.history[:-300]
        try:
            with open(self._hist_path(room), "a", encoding="utf-8") as f:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ------------------------------------------------ комнаты
    def _add_room(self, code):
        r = Room(code)
        if not r.code:
            return None
        with self.lock:
            if r.tag in self.rooms:
                return self.rooms[r.tag]
            self.rooms[r.tag] = r
        self._load_history(r)
        return r

    def join(self, code):
        r = self._add_room(code)
        if r is None:
            return None
        if r.code not in self.cfg["rooms"]:
            self.cfg["rooms"].append(r.code)
            self.save_cfg()
        r.next_lookup = 0
        if self.running:
            self._lan_hello(r)
        return r

    def leave(self, code):
        r = self.room(code)
        if r is None or r.code == LOBBY:
            return
        self._send_ctrl_all(r, {"t": "bye", "id": self.pid})
        with self.lock:
            self.rooms.pop(r.tag, None)
        if r.code in self.cfg["rooms"]:
            self.cfg["rooms"].remove(r.code)
            self.save_cfg()

    def room(self, code):
        code = " ".join((code or "").strip().lower().split())
        with self.lock:
            return next((r for r in self.rooms.values() if r.code == code), None)

    def room_list(self):
        with self.lock:
            return [r.code for r in self.rooms.values()]

    def peers(self, code):
        r = self.room(code)
        if r is None:
            return []
        now = time.time()
        with self.lock:
            return [dict(id=pid, **{k: v for k, v in p.items() if k != "addrs"})
                    for pid, p in r.peers.items() if now - p["seen"] < 60]

    # ------------------------------------------------ запуск
    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:   # Windows: иначе ICMP «порт закрыт» роняет recvfrom
            s.ioctl(socket.SIO_UDP_CONNRESET, False)
        except (AttributeError, OSError, ValueError):
            pass
        for port in (self.cfg.get("port") or PORT, PORT, 0):
            try:
                s.bind(("0.0.0.0", port))
                break
            except OSError:
                continue
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        self.sock = s
        self.port = s.getsockname()[1]
        self.running = True
        threading.Thread(target=self._run, name="p2p-node", daemon=True).start()

    def stop(self):
        if not self.running:
            return
        for r in list(self.rooms.values()):
            self._send_ctrl_all(r, {"t": "bye", "id": self.pid})
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass

    def _sendto(self, data, addr):
        try:
            self.sock.sendto(data, addr)
        except (OSError, AttributeError):
            pass

    def _run(self):
        self.local_ips = _local_ips()
        for host, port in BOOTSTRAP:
            try:
                self.bootstrap_addrs.append((socket.gethostbyname(host), port))
            except OSError:
                pass
        for a in self.bootstrap_addrs:
            self._dht_query(a, "find_node", {"target": self.nid}, self._on_find_node_reply)
        next_tick, next_hello, next_status = 0.0, 0.0, 0.0
        while self.running:
            try:
                rd, _, _ = select.select([self.sock], [], [], 0.25)
            except (OSError, ValueError):
                break
            if rd:
                for _ in range(200):          # вычитываем всё, что пришло
                    try:
                        data, addr = self.sock.recvfrom(65535)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    try:
                        self._on_packet(data, addr)
                    except Exception:
                        pass
                    try:
                        if not select.select([self.sock], [], [], 0)[0]:
                            break
                    except (OSError, ValueError):
                        break
            now = time.time()
            if now >= next_tick:
                next_tick = now + 1.0
                try:
                    self._dht_tick(now)
                except Exception:
                    pass
            if now >= next_hello:
                next_hello = now + 15
                try:
                    self._hello_tick(now)
                except Exception:
                    pass
            if now >= next_status:
                next_status = now + 3
                self.on_event("status", None, self.status())

    def status(self):
        with self.lock:
            return {"dht": len(self.nodes), "port": self.port, "ext": self.ext_addr,
                    "rooms": {r.code: len([p for p in r.peers.values() if time.time() - p["seen"] < 60])
                              for r in self.rooms.values()}}

    # ------------------------------------------------ входящие пакеты
    def _on_packet(self, data, addr):
        if data[:1] == b"d":
            self._on_dht(data, addr)
            return
        if data[:2] != MAGIC or len(data) < 36 or data[2] != VER:
            return
        typ, tag = data[3:4], data[4:12]
        room = self.rooms.get(tag)
        if room is None:
            return
        body = room.open(data)
        if body is None:
            return
        if typ == T_CTRL:
            try:
                msg = json.loads(body.decode("utf-8"))
            except ValueError:
                return
            self._on_ctrl(room, msg, addr)
        elif typ == T_AUDIO and len(body) > 8:
            pid = body[:6].hex()
            seq = struct.unpack(">H", body[6:8])[0]
            self._touch(room, pid, addr)
            self.on_audio(room.code, pid, seq, body[8:])
        elif typ == T_VIDEO and len(body) > 10:
            pid = body[:6].hex()
            self._touch(room, pid, addr)
            if pid in self.watching.get(room.tag, ()):
                self.on_video(room.code, pid, body[10:])

    def _touch(self, room, pid, addr):
        p = room.peers.get(pid)
        if p is not None:
            p["seen"] = time.time()
            p["addr"] = addr

    def _on_ctrl(self, room, m, addr):
        t = m.get("t")
        pid = str(m.get("id", ""))[:12]
        if pid == self.pid:
            return
        if t == "hello":
            with self.lock:
                new = pid not in room.peers
                old = room.peers.get(pid, {})
                # локальный адрес лучше внешнего: если уже есть прямой LAN — не меняем на WAN
                cur = old.get("addr")
                if cur and _is_private(cur[0]) and not _is_private(addr[0]) \
                        and time.time() - old.get("seen", 0) < 30:
                    addr = cur
                room.peers[pid] = {"addr": addr, "name": str(m.get("name", "?"))[:24],
                                   "voice": bool(m.get("voice")), "share": bool(m.get("share")),
                                   "muted": bool(m.get("muted")), "seen": time.time(),
                                   "av": str(m.get("av") or "")[:12], "own": bool(m.get("own")),
                                   "sq": str(m.get("sq") or "")[:24]}
            if m.get("you") and not _is_private(addr[0]):
                self.ext_addr = tuple(m["you"])
            if new or m.get("re"):
                self._send_hello(room, addr, reply=not m.get("re"))
            if self.on_custom:
                self.on_custom(room.code, m, pid, new)
            if new:
                # отдаём новенькому недавнюю историю — пусть догонит
                for h in room.history[-40:]:
                    self._send_ctrl(room, {"t": "msg", "id": self.pid, "m": h}, addr)
                self.on_event("peers", room.code, self.peers(room.code))
            elif any(old.get(k) != room.peers[pid][k] for k in ("voice", "share", "name", "muted", "av", "sq")):
                self.on_event("peers", room.code, self.peers(room.code))
            for ip, port in (m.get("peers") or [])[:20]:
                a = (str(ip), int(port))
                if a != addr and not self._is_me(a) and not self._known_addr(room, a):
                    self._send_hello(room, a)
        elif t == "msg":
            mm = m.get("m") or {}
            mid = str(mm.get("id", ""))
            if not mid or mid in room.seen_msgs:
                return
            text = str(mm.get("text", ""))[:MAX_TEXT]
            msg = {"id": mid, "from": str(mm.get("from", ""))[:12], "name": str(mm.get("name", "?"))[:24],
                   "ts": float(mm.get("ts") or time.time()), "text": text, "av": str(mm.get("av") or "")[:12]}
            room.seen_msgs[mid] = msg["ts"]
            self._append_history(room, msg)
            self.on_event("msg", room.code, msg)
            self._flood(room, msg, exclude=addr)
            self._touch(room, pid, addr)
        elif t == "bye":
            with self.lock:
                room.peers.pop(pid, None)
            self.watchers.discard((room.tag, pid))
            self.on_event("peers", room.code, self.peers(room.code))
        elif t == "watch":
            if m.get("on"):
                self.watchers.add((room.tag, pid))
            else:
                self.watchers.discard((room.tag, pid))
            self._touch(room, pid, addr)
            self.on_event("watchers", room.code, len(self.watchers))
        elif self.on_custom:
            self._touch(room, pid, addr)
            self.on_custom(room.code, m, pid, False)

    def _is_me(self, a):
        return a[1] == self.port and (a[0] in self.local_ips or a[0].startswith("127.")) \
            or (self.ext_addr is not None and tuple(a) == tuple(self.ext_addr))

    def _known_addr(self, room, a):
        return any(tuple(p["addr"]) == tuple(a) for p in room.peers.values())

    # ------------------------------------------------ отправка
    def _send_ctrl(self, room, obj, addr):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._sendto(room.seal(T_CTRL, body), addr)

    def _send_ctrl_all(self, room, obj, exclude=None):
        now = time.time()
        for p in list(room.peers.values()):
            if now - p["seen"] < 60 and p["addr"] != exclude:
                self._send_ctrl(room, obj, p["addr"])

    def _hello(self, room, reply=False):
        now = time.time()
        peers = [list(p["addr"]) for p in room.peers.values() if now - p["seen"] < 60][:20]
        h = {"t": "hello", "id": self.pid, "name": self.name, "peers": peers,
             "voice": self.voice_room == room.tag, "share": self.share_room == room.tag,
             "muted": self.muted, "re": reply, "sq": self.share_label if self.share_room == room.tag else ""}
        if self.hello_extra:
            try:
                h.update(self.hello_extra())
            except Exception:
                pass
        return h

    def _send_hello(self, room, addr, reply=False):
        h = self._hello(room, reply)
        h["you"] = list(addr)
        self._send_ctrl(room, h, addr)

    def send_to(self, code, peer_id, obj):
        """Сообщение одному участнику комнаты (True — он в сети)."""
        r = self.room(code)
        p = r.peers.get(peer_id) if r else None
        if p is None:
            return False
        obj = dict(obj, id=self.pid)
        self._send_ctrl(r, obj, p["addr"])
        return True

    def send_all(self, code, obj, exclude_pid=None):
        r = self.room(code)
        if r is None:
            return
        obj = dict(obj, id=self.pid)
        now = time.time()
        for pid, p in list(r.peers.items()):
            if pid != exclude_pid and now - p["seen"] < 60:
                self._send_ctrl(r, obj, p["addr"])

    def broadcast_hello(self, room=None):
        for r in ([room] if room else list(self.rooms.values())):
            for p in list(r.peers.values()):
                self._send_hello(r, p["addr"])

    def _lan_hello(self, room):
        targets = {("255.255.255.255", PORT)}
        for ip in self.local_ips:
            parts = ip.split(".")
            targets.add((".".join(parts[:3] + ["255"]), PORT))
            if parts[0] == "26":   # Radmin VPN — сеть 26.0.0.0/8
                targets.add(("26.255.255.255", PORT))
        for t in targets:
            self._send_hello(room, t)

    def _hello_tick(self, now):
        for r in list(self.rooms.values()):
            with self.lock:
                gone = [pid for pid, p in r.peers.items() if now - p["seen"] > 75]
                for pid in gone:
                    r.peers.pop(pid, None)
            if gone:
                self.on_event("peers", r.code, self.peers(r.code))
            for p in list(r.peers.values()):
                self._send_hello(r, p["addr"])
            self._lan_hello(r)
            if len(r.seen_msgs) > 2000:
                for k in sorted(r.seen_msgs, key=r.seen_msgs.get)[:1000]:
                    r.seen_msgs.pop(k, None)

    def _flood(self, room, msg, exclude=None):
        self._send_ctrl_all(room, {"t": "msg", "id": self.pid, "m": msg}, exclude=exclude)

    def send_text(self, code, text):
        r = self.room(code)
        text = (text or "").strip()[:MAX_TEXT]
        if r is None or not text:
            return None
        msg = {"id": os.urandom(8).hex(), "from": self.pid, "name": self.name, "ts": time.time(), "text": text,
               "av": self.cfg.get("avatar") or ""}
        r.seen_msgs[msg["id"]] = msg["ts"]
        self._append_history(r, msg)
        self._flood(r, msg)
        return msg

    # голос: пакеты только тем, кто тоже в голосе этой комнаты
    def set_voice(self, code):
        r = self.room(code) if code else None
        self.voice_room = r.tag if r else None
        self.broadcast_hello()

    def set_muted(self, muted):
        self.muted = bool(muted)
        self.broadcast_hello()

    def send_audio(self, seq, payload):
        r = self.rooms.get(self.voice_room) if self.voice_room else None
        if r is None:
            return
        body = bytes.fromhex(self.pid) + struct.pack(">H", seq & 0xFFFF) + payload
        pkt = None
        now = time.time()
        for p in list(r.peers.values()):
            if p.get("voice") and now - p["seen"] < 60:
                pkt = pkt or r.seal(T_AUDIO, body)
                self._sendto(pkt, p["addr"])

    # экран
    def set_share(self, code):
        r = self.room(code) if code else None
        self.share_room = r.tag if r else None
        if r is None:
            self.watchers.clear()
        self.broadcast_hello()

    def watch(self, code, peer_id, on=True):
        """Начать или перестать смотреть стрим участника."""
        r = self.room(code)
        if r is None or not peer_id:
            return
        cur = self.watching.setdefault(r.tag, set())
        if on:
            cur.add(peer_id)
        else:
            cur.discard(peer_id)
        if peer_id in r.peers:
            self._send_ctrl(r, {"t": "watch", "id": self.pid, "on": bool(on)}, r.peers[peer_id]["addr"])

    def refresh_watch(self):
        """Раз в несколько секунд напоминаем, что смотрим (на случай потери пакета)."""
        for tag, pids in list(self.watching.items()):
            r = self.rooms.get(tag)
            for pid in list(pids):
                if r and pid in r.peers:
                    self._send_ctrl(r, {"t": "watch", "id": self.pid, "on": True}, r.peers[pid]["addr"])

    def send_video(self, seq, chunk):
        r = self.rooms.get(self.share_room) if self.share_room else None
        if r is None:
            return
        body = bytes.fromhex(self.pid) + struct.pack(">I", seq & 0xFFFFFFFF) + chunk
        pkt = None
        for tag, pid in list(self.watchers):
            p = r.peers.get(pid) if tag == r.tag else None
            if p:
                pkt = pkt or r.seal(T_VIDEO, body)
                self._sendto(pkt, p["addr"])

    # ------------------------------------------------ DHT
    def _dht_query(self, addr, q, args, cb=None):
        self.tid = (self.tid + 1) & 0xFFFF
        t = struct.pack(">H", self.tid)
        a = dict(args)
        a["id"] = self.nid
        self.tx[t] = (cb, time.time(), addr)
        self._sendto(bencode({"t": t, "y": "q", "q": q, "a": a}), addr)

    def _add_node(self, nid, addr):
        if len(nid) != 20 or addr[1] == 0 or self._is_me(addr):
            return
        with self.lock:
            if addr in self.nodes or len(self.nodes) < 400:
                self.nodes[addr] = (nid, time.time())

    def _closest(self, target, n=8):
        with self.lock:
            items = list(self.nodes.items())
        items.sort(key=lambda kv: _xor(kv[1][0], target))
        return [(v[0], a) for a, v in items[:n]]

    def _on_dht(self, data, addr):
        try:
            m = bdecode(data)
        except (ValueError, IndexError):
            return
        if not isinstance(m, dict):
            return
        y = m.get(b"y")
        if y == b"r":
            r = m.get(b"r") or {}
            nid = r.get(b"id", b"")
            self._add_node(nid, addr)
            ip = m.get(b"ip")
            if isinstance(ip, bytes) and len(ip) == 6:
                ext = _compact_peer(ip)
                if ext and not _is_private(ext[0]):
                    self.ext_addr = ext
            entry = self.tx.pop(m.get(b"t"), None)
            if entry and entry[0]:
                entry[0](addr, r)
        elif y == b"q":
            a = m.get(b"a") or {}
            q = m.get(b"q")
            nid = a.get(b"id", b"")
            self._add_node(nid, addr)
            resp = {"id": self.nid}
            if q in (b"find_node", b"get_peers"):
                target = a.get(b"target") or a.get(b"info_hash") or self.nid
                resp["nodes"] = b"".join(n + socket.inet_aton(ad[0]) + struct.pack(">H", ad[1])
                                         for n, ad in self._closest(target, 8))
                if q == b"get_peers":
                    resp["token"] = hashlib.sha1(addr[0].encode() + self.nid).digest()[:4]
            self._sendto(bencode({"t": m.get(b"t", b""), "y": "r", "r": resp}), addr)

    def _on_find_node_reply(self, addr, r):
        for nid, a in _compact_nodes(r.get(b"nodes", b""))[:16]:
            self._add_node(nid, a)

    def _dht_tick(self, now):
        # забытые запросы
        for t, (cb, sent, addr) in list(self.tx.items()):
            if now - sent > 10:
                self.tx.pop(t, None)
                with self.lock:
                    self.nodes.pop(addr, None)
        if len(self.nodes) < 20 and self.bootstrap_addrs and int(now) % 10 == 0:
            for a in self.bootstrap_addrs:
                self._dht_query(a, "find_node", {"target": self.nid}, self._on_find_node_reply)
        if len(self.nodes) < 8:
            return
        for room in list(self.rooms.values()):
            lk = room.lookup
            if lk is None:
                if now >= room.next_lookup:
                    room.lookup = lk = {"start": now, "cand": {}, "asked": set(), "tokens": {}, "inflight": 0}
                    for nid, a in self._closest(room.infohash, 16):
                        lk["cand"][a] = nid
                else:
                    continue
            self._lookup_step(room, lk, now)

    def _lookup_step(self, room, lk, now):
        ih = room.infohash
        ordered = sorted(lk["cand"].items(), key=lambda kv: _xor(kv[1], ih))
        top = ordered[:8]
        done = all(a in lk["asked"] for a, _ in top) and lk["inflight"] == 0
        if done or now - lk["start"] > 25:
            # объявляем себя у ближайших, кто дал токен
            for a, nid in top:
                tok = lk["tokens"].get(a)
                if tok:
                    self._dht_query(a, "announce_peer", {"info_hash": ih, "port": self.port,
                                                         "implied_port": 1, "token": tok})
            room.lookup = None
            # пока в комнате пусто — ищем чаще
            alone = not any(time.time() - p["seen"] < 60 for p in room.peers.values())
            room.next_lookup = now + (20 if alone else 240)
            return
        for a, nid in ordered[:16]:
            if lk["inflight"] >= 6:
                break
            if a in lk["asked"]:
                continue
            lk["asked"].add(a)
            lk["inflight"] += 1

            def cb(addr, r, room=room, lk=lk):
                lk["inflight"] = max(0, lk["inflight"] - 1)
                tok = r.get(b"token")
                if tok:
                    lk["tokens"][addr] = tok
                for nid2, a2 in _compact_nodes(r.get(b"nodes", b"")):
                    if a2 not in lk["cand"] and len(lk["cand"]) < 200:
                        lk["cand"][a2] = nid2
                        self._add_node(nid2, a2)
                for v in r.get(b"values", []) or []:
                    pa = _compact_peer(v) if isinstance(v, bytes) else None
                    if pa and not self._is_me(pa) and not self._known_addr(room, pa):
                        self._send_hello(room, pa)      # пробиваем NAT навстречу
            self._dht_query(a, "get_peers", {"info_hash": ih}, cb)
        # таймаут ответа: не держим inflight вечно
        if lk["inflight"] and now - lk["start"] > 12:
            lk["inflight"] = 0

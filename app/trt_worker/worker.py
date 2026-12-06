"""
Плавность через TensorRT (NVIDIA): запускается отдельным Python из
%APPDATA%\\Нарезчик\\tools\\trt\\python, а не внутри Lumon.

ffmpeg (декодер) → сырые кадры RGB в памяти → RIFE 4.26 на видеокарте (TensorRT, FP16)
→ сырые кадры → ffmpeg (кодировщик) → видео без звука. Ни одной картинки на диске.

Аргумент — путь к JSON с настройками (его пишет app/interp.py). В stderr пишет строки:
  PROG <готово> <всего>      — прогресс
  INFO <текст>               — для лога
  STAGE <текст>              — что сейчас происходит (сборка движка и т. п.)
Архитектура IFNet и warp — из vs-rife (HolyWu, MIT), файлы рядом.
"""
import json
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import sys
import threading
import time
from fractions import Fraction

os.environ.setdefault("CUDA_MODULE_LOADING", "LAZY")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import numpy as np  # noqa: E402
import torch  # noqa: E402
import torch.nn.functional as F  # noqa: E402

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def say(kind, text=""):
    sys.stderr.write(f"{kind} {text}\n")
    sys.stderr.flush()


def build_model(cfg, device, dtype, pw, ph, scale):
    from ifnet_v4_26 import Head, IFNet
    sd = torch.load(cfg["weights"], map_location="cpu", mmap=True)
    sd = {k.replace("module.", ""): v for k, v in sd.items() if "module." in k}
    with torch.device("meta"):
        flownet = IFNet(scale, False)
    flownet.load_state_dict(sd, strict=False, assign=True)
    flownet.eval().to(device, dtype)
    enc_sd = {k.replace("encode.", ""): v for k, v in sd.items() if "encode." in k}
    with torch.device("meta"):
        encode = Head()
    encode.load_state_dict(enc_sd, assign=True)
    encode.eval().to(device, dtype)
    if not cfg.get("trt", True):
        return flownet, encode, "PyTorch CUDA"
    try:
        import tensorrt
        import torch_tensorrt
    except Exception as e:  # noqa
        say("INFO", f"TensorRT не загрузился ({e}), считаю через PyTorch CUDA")
        return flownet, encode, "PyTorch CUDA"
    name = (f"rife4.26_{pw}x{ph}_fp16_scale-{scale}_{torch.cuda.get_device_name(device)}"
            f"_trt-{tensorrt.__version__}").replace(" ", "_")
    eng_dir = cfg["engines"]
    os.makedirs(eng_dir, exist_ok=True)
    fpath = os.path.join(eng_dir, name + ".ts")
    epath = fpath + ".encode"
    if not (os.path.isfile(fpath) and os.path.isfile(epath)):
        say("STAGE", f"Готовлю TensorRT под {pw}×{ph} — один раз, несколько минут…")
        fin = (torch.zeros([1, 3, ph, pw], dtype=dtype, device=device),
               torch.zeros([1, 3, ph, pw], dtype=dtype, device=device),
               torch.zeros([1, 1, ph, pw], dtype=dtype, device=device),
               torch.zeros([2], dtype=torch.float, device=device),
               torch.zeros([1, 2, ph, pw], dtype=torch.float, device=device),
               torch.zeros([1, 4, ph, pw], dtype=dtype, device=device),
               torch.zeros([1, 4, ph, pw], dtype=dtype, device=device))
        ein = (torch.zeros([1, 3, ph, pw], dtype=dtype, device=device),)
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w")
        prog = torch.export.export(flownet, fin)
        trt_f = torch_tensorrt.dynamo.compile(prog, fin, device=device, num_avg_timing_iters=4,
                                              min_block_size=1, use_explicit_typing=True)
        # C++-часть torch не понимает кириллицу в пути (%APPDATA%\Нарезчик): сохраняем во
        # временную папку с латинским путём и переносим средствами Python
        tmpd = tempfile.mkdtemp(prefix="lumon_trt_")
        try:
            torch_tensorrt.save(trt_f, os.path.join(tmpd, "f.ts"), output_format="torchscript", inputs=fin)
            prog = torch.export.export(encode, ein)
            trt_e = torch_tensorrt.dynamo.compile(prog, ein, device=device, num_avg_timing_iters=4,
                                                  min_block_size=1, use_explicit_typing=True)
            torch_tensorrt.save(trt_e, os.path.join(tmpd, "e.ts"), output_format="torchscript", inputs=ein)
            shutil.move(os.path.join(tmpd, "e.ts"), epath)
            shutil.move(os.path.join(tmpd, "f.ts"), fpath)
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    with open(fpath, "rb") as f:                   # загрузка из файла-объекта — тоже из-за кириллицы
        flownet = torch.jit.load(f, map_location=device).eval()
    with open(epath, "rb") as f:
        encode = torch.jit.load(f, map_location=device).eval()
    return flownet, encode, "TensorRT"


def process(cfg, cache):
    """Одно задание. cache — уже загруженные движки {(pw, ph, scale): (flownet, encode, имя)}."""
    w, h = cfg["width"], cfg["height"]
    rate = Fraction(cfg["rate"])
    q = Fraction(cfg["factor"])
    num, den = q.numerator, q.denominator
    if not torch.cuda.is_available():
        raise SystemExit("CUDA недоступна: нужна видеокарта NVIDIA со свежим драйвером")
    torch.set_float32_matmul_precision("high")
    device = torch.device("cuda", 0)
    dtype = torch.half
    scale = 0.5 if w * h > 2560 * 1440 else 1.0
    tmp = max(64, int(64 / scale))
    pw, ph = math.ceil(w / tmp) * tmp, math.ceil(h / tmp) * tmp
    pad = (0, pw - w, 0, ph - h)
    need_pad = pw != w or ph != h

    key = (pw, ph, scale)
    if key not in cache:
        cache.clear()                       # другой размер — старый движок больше не нужен
        torch.cuda.empty_cache()
        cache[key] = build_model(cfg, device, dtype, pw, ph, scale)
    flownet, encode, engine = cache[key]
    say("INFO", f"Движок: {engine}, {torch.cuda.get_device_name(device)}, {pw}×{ph}, scale {scale}")

    tdiv = torch.tensor([(pw - 1.0) / 2.0, (ph - 1.0) / 2.0], dtype=torch.float, device=device)
    hor = torch.linspace(-1.0, 1.0, pw, dtype=torch.float, device=device).view(1, 1, 1, pw).expand(-1, -1, ph, -1)
    ver = torch.linspace(-1.0, 1.0, ph, dtype=torch.float, device=device).view(1, 1, ph, 1).expand(-1, -1, -1, pw)
    grid = torch.cat([hor, ver], 1)

    # ---- декодер: сырые кадры в stdout, склейки сцен — showinfo в stderr
    dec = subprocess.Popen(cfg["decode_cmd"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, bufsize=0)
    cuts = set()
    dec_tail = []

    def dec_err():
        for raw in dec.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            m = re.search(r"pts_time:\s*([\d.]+)", line)
            if m:
                cuts.add(int(round(float(m.group(1)) * float(rate))))
            else:
                dec_tail.append(line)
                del dec_tail[:-30]
    threading.Thread(target=dec_err, daemon=True).start()

    fsize = w * h * 3
    inq = queue.Queue(maxsize=8)

    def reader():
        # каждый кадр читается прямо в закреплённую (pinned) память: копия на видеокарту
        # идёт асинхронно, без лишнего bytes(); освобождённые буферы torch переиспользует сам
        while True:
            t = torch.empty(fsize, dtype=torch.uint8, pin_memory=True)
            buf = memoryview(t.numpy())
            got = 0
            while got < fsize:
                r = dec.stdout.readinto(buf[got:])
                if not r:
                    break
                got += r
            if got < fsize:
                inq.put(None)
                return
            inq.put(t)
    threading.Thread(target=reader, daemon=True).start()

    # ---- кодировщик: сырые кадры в stdin
    enc = subprocess.Popen(cfg["encode_cmd"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    enc_tail = []

    def enc_err():
        for raw in enc.stderr:
            enc_tail.append(raw.decode("utf-8", "replace").rstrip())
            del enc_tail[:-30]
    threading.Thread(target=enc_err, daemon=True).start()
    outq = queue.Queue(maxsize=8)
    werr = []

    def writer():
        try:
            while True:
                item = outq.get()
                if item is None:
                    break
                data, ev = item
                if ev is not None:
                    ev.synchronize()            # ждём только этот кадр, видеокарта считает дальше
                enc.stdin.write(memoryview(data.numpy()))
        except Exception as e:  # noqa
            werr.append(e)
        finally:
            try:
                enc.stdin.close()
            except Exception:
                pass
    wt = threading.Thread(target=writer, daemon=True)
    wt.start()

    def to_gpu(arr):
        t = arr.to(device, non_blocking=True).view(h, w, 3)
        t = t.permute(2, 0, 1).unsqueeze(0).to(dtype).div_(255.0)
        if need_pad:
            t = F.pad(t, pad)
        return t

    def to_cpu(t):
        t = t[:, :, :h, :w] if need_pad else t
        t = t.squeeze(0).permute(1, 2, 0).mul(255.0).round_().clamp_(0, 255).to(torch.uint8)
        host = torch.empty((h, w, 3), dtype=torch.uint8, pin_memory=True)
        host.copy_(t, non_blocking=True)    # скачивание идёт в очереди видеокарты, не тормозит цикл
        ev = torch.cuda.Event()
        ev.record()
        return host, ev

    def push(item):
        if werr:
            raise RuntimeError(f"кодировщик упал: {werr[0]}\n" + "\n".join(enc_tail[-15:]))
        outq.put(item)

    tcache = {}

    def tstep(tt):
        ts = tcache.get(tt)
        if ts is None:
            ts = tcache[tt] = torch.full([1, 1, ph, pw], float(tt), dtype=dtype, device=device)
        return ts

    total_est = int(cfg.get("frames_est", 0) * q)
    done = 0
    t_last = 0.0
    cur = inq.get()
    if cur is None:
        raise SystemExit("Декодер не выдал ни одного кадра:\n" + "\n".join(dec_tail[-15:]))
    i = 0                                   # номер кадра cur
    cur_raw = cur
    cur_t = to_gpu(cur)
    with torch.inference_mode():
        cur_f = encode(cur_t)
        n = 0                               # номер выходного кадра
        nxt_raw = inq.get()
        while True:
            nxt_t = nxt_f = None
            if nxt_raw is not None:
                nxt_t = to_gpu(nxt_raw)
                nxt_f = encode(nxt_t)
            # все выходные кадры, у которых real_n == i
            while n * den // num == i:
                tt = Fraction(n * den % num, num)
                if tt == 0:
                    push((cur_raw, None))
                elif nxt_raw is None:
                    push((cur_raw, None))       # хвост: повторить последний кадр
                elif (i + 1) in cuts:
                    push((cur_raw if tt < Fraction(1, 2) else nxt_raw, None))
                else:
                    out = flownet(cur_t, nxt_t, tstep(tt), tdiv, grid, cur_f, nxt_f)
                    push(to_cpu(out))
                n += 1
                done += 1
                now = time.time()
                if now - t_last > 0.5:
                    say("PROG", f"{done} {max(total_est, done)}")
                    t_last = now
            if nxt_raw is None:
                break
            i += 1
            cur_raw, cur_t, cur_f = nxt_raw, nxt_t, nxt_f
            nxt_raw = inq.get()
    outq.put(None)
    wt.join()
    enc.wait()
    dec.wait()
    say("PROG", f"{done} {done}")
    if werr or enc.returncode != 0:
        raise SystemExit("Кодировщик завершился с ошибкой:\n" + "\n".join(enc_tail[-20:]))
    if dec.returncode != 0:
        raise SystemExit("Декодер завершился с ошибкой:\n" + "\n".join(dec_tail[-20:]))
    say("INFO", f"Кадров исходника: {i + 1}, новых: {done}, склеек: {len([c for c in cuts if c > 0])}")


def serve():
    """
    Режим очереди: модель и движок грузятся один раз на все файлы. В stdin приходят пути
    к JSON-заданиям (по строке), после каждого в stderr пишется «DONE 0» или «DONE 1».
    Пустой stdin (Lumon закрыл его или закрылся сам) — выход.
    """
    import traceback
    cache = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            break
        path = line.decode("utf-8").strip()
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                process(json.load(f), cache)
            say("DONE", "0")
        except BaseException as e:  # noqa
            msg = str(e) if isinstance(e, SystemExit) else traceback.format_exc()
            for ln in (msg or "ошибка").splitlines():
                say("ERR", ln)
            say("DONE", "1")


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        serve()
    else:
        with open(sys.argv[1], encoding="utf-8") as f:
            process(json.load(f), {})

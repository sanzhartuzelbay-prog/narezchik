"""Рисует иконку программы: кадр плёнки, разрезанный жёлтой линией (как маркер в AE)."""
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
S = 1024  # рисуем крупно, потом уменьшаем — так края гладкие


def draw():
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    # фон — тёмный скруглённый квадрат
    d.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, fill=(35, 35, 38, 255))
    # плёнка
    x0, x1, y0, y1 = 190, S - 190, 250, S - 250
    d.rounded_rectangle([x0, y0, x1, y1], radius=40, fill=(225, 225, 230, 255))
    # перфорация сверху и снизу
    hole_w, hole_h, n = 52, 46, 6
    gap = (x1 - x0 - n * hole_w) / (n + 1)
    for i in range(n):
        hx = x0 + gap + i * (hole_w + gap)
        for hy in (y0 + 28, y1 - 28 - hole_h):
            d.rounded_rectangle([hx, hy, hx + hole_w, hy + hole_h], radius=10,
                                fill=(35, 35, 38, 255))
    # два кадра внутри плёнки
    fy0, fy1 = y0 + 105, y1 - 105
    mid = S // 2
    d.rounded_rectangle([x0 + 40, fy0, mid - 30, fy1], radius=18, fill=(47, 111, 216, 255))
    d.rounded_rectangle([mid + 30, fy0, x1 - 40, fy1], radius=18, fill=(47, 111, 216, 255))
    # жёлтая линия разреза
    d.rounded_rectangle([mid - 16, 150, mid + 16, S - 150], radius=16, fill=(255, 196, 0, 255))
    d.polygon([(mid - 70, 150), (mid + 70, 150), (mid, 240)], fill=(255, 196, 0, 255))
    return im


big = draw()
sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
big.resize((256, 256), Image.LANCZOS).save(HERE / "icon.ico", sizes=[(s, s) for s in sizes])
big.resize((512, 512), Image.LANCZOS).save(HERE / "icon.png")
print("ok")

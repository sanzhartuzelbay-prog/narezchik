"""Иконка программы из логотипа Lumon (packaging/lumon_logo.png): логотип на тёмном скруглённом квадрате."""
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
S = 1024


def draw():
    logo = Image.open(HERE / "lumon_logo.png").convert("RGB")
    # всё, что заметно светлее фона, — логотип; вырезаем его по рамке
    gray = logo.convert("L")
    mask = gray.point(lambda v: 255 if v > 60 else 0)
    box = mask.getbbox()
    logo, mask = logo.crop(box), mask.crop(box)
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([24, 24, S - 24, S - 24], radius=210, fill=(19, 19, 19, 255))
    w = int(S * 0.86)
    h = int(logo.height * w / logo.width)
    logo = logo.resize((w, h), Image.LANCZOS)
    alpha = gray.crop(box).resize((w, h), Image.LANCZOS).point(lambda v: min(255, max(0, (v - 25) * 3)))
    im.paste(logo, ((S - w) // 2, (S - h) // 2), alpha)
    return im


big = draw()
sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
big.resize((256, 256), Image.LANCZOS).save(HERE / "icon.ico", sizes=[(s, s) for s in sizes])
big.resize((512, 512), Image.LANCZOS).save(HERE / "icon.png")
print("ok")

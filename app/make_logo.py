#!/usr/bin/env python3
"""Genere le logo de l'app : carre bleu encre, point REC rouge, onde sonore blanche."""
from pathlib import Path

from PIL import Image, ImageDraw

S = 1024
OUT = Path(__file__).resolve().parent / "assets"


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def make_logo(size=1024):
    top = (36, 59, 84)      # #243B54
    bottom = (17, 27, 40)   # #111B28
    img = Image.new("RGB", (size, size), bottom)
    d = ImageDraw.Draw(img)
    for y in range(size):
        d.line([(0, y), (size, y)], fill=lerp(top, bottom, y / size))

    # masque carre arrondi
    mask = Image.new("L", (size, size), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.225), fill=255)

    overlay = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    # point REC
    cx, cy, r = int(size * 0.335), int(size * 0.5), int(size * 0.152)
    od.ellipse([cx - r - 14, cy - r - 14, cx + r + 14, cy + r + 14],
               outline=(255, 255, 255, 46), width=10)
    od.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(224, 49, 49, 255))
    # reflet
    hr = int(r * 0.42)
    od.ellipse([cx - int(r * 0.45), cy - int(r * 0.62),
                cx - int(r * 0.45) + hr, cy - int(r * 0.62) + hr * 2 // 3],
               fill=(255, 255, 255, 70))

    # onde sonore blanche
    heights = [0.16, 0.34, 0.48, 0.38, 0.24, 0.12]
    bw = int(size * 0.055)
    gap = int(size * 0.035)
    x = int(size * 0.555)
    for h in heights:
        bh = int(size * h)
        od.rounded_rectangle([x, cy - bh // 2, x + bw, cy + bh // 2],
                             radius=bw // 2, fill=(244, 248, 251, 255))
        x += bw + gap

    img_rgba = img.convert("RGBA")
    img_rgba.alpha_composite(overlay)
    img_rgba.putalpha(mask)
    return img_rgba


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    logo = make_logo()
    for name, size in [("logo-512.png", 512), ("logo-256.png", 256), ("logo-128.png", 128)]:
        logo.resize((size, size), Image.LANCZOS).save(OUT / name)
        print("ecrit", OUT / name)


if __name__ == "__main__":
    main()

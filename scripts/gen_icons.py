#!/usr/bin/env python3
"""生成网站图标套件（从 1024px 母版缩放出各尺寸）。

用法：python scripts/gen_icons.py 母版.png      （需要 Pillow：pip install pillow）
"""
import sys
from pathlib import Path

from PIL import Image

if len(sys.argv) != 2:
    sys.exit("用法：python scripts/gen_icons.py 母版.png（1024x1024）")
SRC = Path(sys.argv[1])
OUT = Path(__file__).resolve().parent.parent / "web" / "public"   # 构建时原样复制到 static/

img = Image.open(SRC).convert("RGB")
img.resize((512, 512), Image.LANCZOS).save(OUT / "icon-512.png", optimize=True)
img.resize((192, 192), Image.LANCZOS).save(OUT / "icon-192.png", optimize=True)
img.resize((180, 180), Image.LANCZOS).save(OUT / "apple-touch-icon.png", optimize=True)
img.resize((256, 256), Image.LANCZOS).save(OUT / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
print("图标生成完毕：", ", ".join(sorted(p.name for p in OUT.iterdir() if p.suffix in (".png", ".ico") and "icon" in p.name or p.name == "favicon.ico")))

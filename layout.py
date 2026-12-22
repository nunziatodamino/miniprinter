"""Render a list of text / image blocks into a 384-dot-wide 1-bit bitmap."""
from __future__ import annotations

import shutil
import subprocess
import textwrap
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

from printer import BYTES_PER_LINE, WIDTH

DOTS_PER_MM = 8  # 203 dpi
MARGIN = 4       # dots on each side for text


@dataclass
class TextBlock:
    text: str = "Hello!"
    size: int = 28
    bold: bool = False
    mono: bool = False
    align: str = "left"  # left | center | right

    def label(self) -> str:
        first = self.text.strip().splitlines()[0] if self.text.strip() else "(empty)"
        return f"Text  · {textwrap.shorten(first, 30, placeholder='…')}"


@dataclass
class ImageBlock:
    path: str = ""
    dither: bool = True
    brightness: float = 1.0
    contrast: float = 1.0
    width_pct: int = 100
    rotate90: bool = False
    invert: bool = False

    def label(self) -> str:
        import os
        return f"Image · {os.path.basename(self.path) or '(none)'}"


@dataclass
class Document:
    blocks: list = field(default_factory=list)
    spacing: int = 12        # dots between blocks
    feed: int = 80           # blank dots after content (to reach the tear bar)
    rotate180: bool = False


@lru_cache(maxsize=None)
def _font_path(bold: bool, mono: bool) -> str | None:
    family = "DejaVu Sans Mono" if mono else "DejaVu Sans"
    if bold:
        family += ":bold"
    if shutil.which("fc-match"):
        try:
            return subprocess.check_output(["fc-match", "-f", "%{file}", family], text=True).strip() or None
        except Exception:
            pass
    return None


@lru_cache(maxsize=64)
def _font(size: int, bold: bool, mono: bool):
    path = _font_path(bold, mono)
    try:
        return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
    except OSError:
        return ImageFont.load_default(size)


def _wrap(text: str, font, max_w: int) -> list[str]:
    lines = []
    for para in text.expandtabs(4).split("\n"):
        if font.getlength(para) <= max_w:
            lines.append(para)
            continue
        cur = None
        for word in para.split(" "):
            cand = word if cur is None else cur + " " + word
            if font.getlength(cand) <= max_w:
                cur = cand
                continue
            if cur is not None:
                lines.append(cur)
            # hard-break words wider than the paper
            while font.getlength(word) > max_w:
                cut = len(word)
                while cut > 1 and font.getlength(word[:cut]) > max_w:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            cur = word
        lines.append(cur or "")
    return lines


def render_text(b: TextBlock) -> Image.Image:
    font = _font(b.size, b.bold, b.mono)
    max_w = WIDTH - 2 * MARGIN
    lines = _wrap(b.text, font, max_w)
    ascent, descent = font.getmetrics()
    line_h = ascent + descent + max(2, b.size // 8)
    img = Image.new("L", (WIDTH, max(1, line_h * len(lines))), 255)
    d = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        w = font.getlength(line)
        x = {"center": (WIDTH - w) / 2, "right": WIDTH - MARGIN - w}.get(b.align, MARGIN)
        d.text((x, i * line_h), line, font=font, fill=0)
    return img.point(lambda p: 255 if p > 140 else 0).convert("1", dither=Image.Dither.NONE)


@lru_cache(maxsize=16)
def _load_gray(path: str, mtime: float) -> Image.Image:
    src = Image.open(path)
    src.draft("L", (WIDTH * 4, WIDTH * 4))  # fast JPEG downscale on load
    src = ImageOps.exif_transpose(src)
    src.thumbnail((WIDTH * 4, WIDTH * 4))
    if src.mode in ("RGBA", "LA", "P", "PA"):
        src = src.convert("RGBA")
        bg = Image.new("RGBA", src.size, (255, 255, 255, 255))
        src = Image.alpha_composite(bg, src)
    return src.convert("L")


def render_image(b: ImageBlock) -> Image.Image:
    import os
    img = _load_gray(b.path, os.path.getmtime(b.path))
    if b.rotate90:
        img = img.rotate(90, expand=True)
    target_w = max(8, WIDTH * b.width_pct // 100)
    h = max(1, round(img.height * target_w / img.width))
    img = img.resize((target_w, h), Image.Resampling.LANCZOS)
    if b.brightness != 1.0:
        img = ImageEnhance.Brightness(img).enhance(b.brightness)
    if b.contrast != 1.0:
        img = ImageEnhance.Contrast(img).enhance(b.contrast)
    if b.invert:
        img = ImageOps.invert(img)
    if b.dither:
        bw = img.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    else:
        bw = img.point(lambda p: 255 if p > 128 else 0).convert("1", dither=Image.Dither.NONE)
    out = Image.new("1", (WIDTH, h), 1)
    out.paste(bw, ((WIDTH - target_w) // 2, 0))
    return out


def render(doc: Document) -> Image.Image:
    """Return the final 1-bit image exactly as it will be printed (before rotation)."""
    parts = []
    for b in doc.blocks:
        try:
            parts.append(render_text(b) if isinstance(b, TextBlock) else render_image(b))
        except Exception as e:  # unreadable image etc.
            parts.append(render_text(TextBlock(text=f"[{e}]", size=16)))
    total = sum(p.height for p in parts) + doc.spacing * max(0, len(parts) - 1) + doc.feed
    canvas = Image.new("1", (WIDTH, max(1, total)), 1)
    y = 0
    for p in parts:
        canvas.paste(p, (0, y))
        y += p.height + doc.spacing
    return canvas


def to_rows(img: Image.Image, rotate180: bool = False) -> bytes:
    """Pack a 1-bit image into printer rows: 48 bytes/line, LSB = leftmost, 1 = black."""
    if img.mode != "1" or img.width != WIDTH:
        raise ValueError("expected a 384-wide 1-bit image")
    if rotate180:
        img = img.rotate(180)
    data = img.tobytes("raw", "1;IR")
    assert len(data) == img.height * BYTES_PER_LINE
    return data

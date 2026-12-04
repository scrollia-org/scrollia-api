"""Work covers in Scrollia's brand (docs/DESIGN.md §17).

Scrollia's own works get their art full bleed, filling the whole cover. The
art alone, with no text, is the work's image (render_art: the blurred header,
the fallback). Each edition's cover lays its title and author over the art,
on a dark gradient that keeps them legible on any image (render_book_cover):
it goes inside the EPUB, because external readers often show the cover alone,
and its thumbnail is what the app and the web show. Other works get a
typographic cover: paper background, title in
Fraunces (ink), a short gold rule, author in Inter caps (ink-soft), the same
frame. Rendered with ImageMagick so the pipeline needs no Python imaging
dependency. Output is deterministic for a given input (metadata stripped).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path

from .common import PROJECT_DIR

FONT_DIR = Path(os.environ.get(
    "SCROLLIA_FONT_DIR",
    PROJECT_DIR / "apps" / "scrollia-android" / "app" / "src" / "main" / "res" / "font",
))
TITLE_FONT = FONT_DIR / "fraunces_semibold.ttf"
AUTHOR_FONT = FONT_DIR / "inter_medium.ttf"
# Non-Latin scripts fall back to Noto (DESIGN.md §3.5).
FALLBACK_SERIF = Path("/usr/share/fonts/noto/NotoSerif-Regular.ttf")
FALLBACK_SANS = Path("/usr/share/fonts/noto/NotoSans-Regular.ttf")

PAPER, INK, INK_SOFT, GOLD, BORDER = "#FAF7F0", "#1A1A18", "#5C5A52", "#B08D3E", "#E5E0D5"
WIDTH, HEIGHT = 1200, 1800
TEXT_WIDTH = 900
TITLE_BOX_HEIGHT = 760
TEMPLATE_VERSION = "2"


def magick_available() -> bool:
    return shutil.which("magick") is not None


def available() -> bool:
    return magick_available() and TITLE_FONT.exists() and AUTHOR_FONT.exists()


def _script(text: str) -> str:
    for ch in text:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            if name.startswith(("CJK", "HIRAGANA", "KATAKANA", "HANGUL")):
                return "cjk"
            if not name.startswith("LATIN"):
                return "other"
    return "latin"


CJK_REGIONS = {"zh": "SC", "zh-Hant": "TC", "ja": "JP", "ko": "KR"}


def _font(text: str, serif: bool, lang: str = "") -> str:
    """Brand font for Latin text, Noto for the rest; chosen per string, so a
    Chinese title keeps a Latin author name in Inter. Han characters take the
    regional forms of the edition's language (fontconfig names, not the .ttc,
    whose first face is Japanese)."""
    script = _script(text)
    if script == "cjk":
        region = CJK_REGIONS.get(lang) or CJK_REGIONS.get(lang.split("-")[0], "JP")
        return f"Noto-Serif-CJK-{region}-SemiBold"
    if script == "other":
        return str(FALLBACK_SERIF if serif else FALLBACK_SANS)
    return str(TITLE_FONT if serif else AUTHOR_FONT)


def _title_pointsize(title: str) -> int:
    n = len(title)
    if n <= 10:
        return 150
    if n <= 22:
        return 124
    if n <= 40:
        return 104
    if n <= 70:
        return 86
    return 70


def signature(title: str, author: str, lang: str = "") -> str:
    return hashlib.sha1(f"{TEMPLATE_VERSION}|{lang}|{title}|{author}".encode()).hexdigest()


def _caption(text: str) -> str:
    # A leading "@" makes ImageMagick read the text from a file.
    return "\\" + text if text.startswith("@") else text


def _run(args: list[str]) -> None:
    subprocess.run(["magick", *args], check=True, capture_output=True)


ART_VERSION = "3"
# the text block over the art: from the bottom, margin, author, rule, title
MARGIN, TITLE_MAX_HEIGHT, OVER_TEXT_WIDTH = 130, 560, 980
SCRIM_HEIGHT = 1150
TREATMENTS = {"line", "painting"}


def art_signature(art: dict) -> str:
    key = f"art{ART_VERSION}|{art['asset']}|{art.get('treatment', 'line')}|{art.get('crop') or ''}"
    return hashlib.sha1(key.encode()).hexdigest()


def book_cover_signature(art: dict, title: str, author: str, lang: str) -> str:
    key = f"{art_signature(art)}|{TEMPLATE_VERSION}|{lang}|{title}|{author}"
    return hashlib.sha1(key.encode()).hexdigest()


def _art(src: Path, art: dict) -> list[str]:
    """The art scaled to cover the whole canvas and cropped to 2:3 around its
    center (or around `crop`, cut first). Transparency is flattened on paper."""
    crop = ["-crop", art["crop"], "+repage"] if art.get("crop") else []
    return [str(src), *crop, "-background", PAPER, "-alpha", "remove", "-alpha", "off",
            "-resize", f"{WIDTH}x{HEIGHT}^", "-gravity", "center", "-extent", f"{WIDTH}x{HEIGHT}"]


def _jpeg(dest: Path) -> list[str]:
    return ["-strip", "-quality", "88", "-sampling-factor", "4:2:0",
            "-define", "jpeg:dct-method=integer", str(dest)]


def render_art(src: Path, dest: Path, art: dict) -> None:
    """A work's image: its art full bleed, no text."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run([*_art(src, art), *_jpeg(dest)])


def _text(text: str, font: str, color: str, pointsize: int, out: Path, max_height: int | None = None,
          kerning: int = 0, width: int = TEXT_WIDTH) -> int:
    """The text as a transparent layer; returns its height."""
    args = ["-background", "none", "-fill", color, "-font", font, "-interline-spacing", "-6",
            "-kerning", str(kerning), "-gravity", "center"]
    _run([*args, "-pointsize", str(pointsize), "-size", f"{width}x", f"caption:{_caption(text)}", str(out)])
    height = int(subprocess.run(["magick", "identify", "-format", "%h", str(out)],
                                check=True, capture_output=True, text=True).stdout)
    if max_height and height > max_height:
        _run([*args, "-size", f"{width}x{max_height}", f"caption:{_caption(text)}", str(out)])
        height = max_height
    return height


def render_book_cover(src: Path, dest: Path, art: dict, title: str, author: str, lang: str) -> None:
    """The cover of an edition: the work's art full bleed and, over its lower
    part, a gradient from clear to ink with the edition's title in paper
    color, the gold rule and the author."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        title_png, author_png = Path(tmp) / "title.png", Path(tmp) / "author.png"
        bottom = MARGIN
        layers = [
            "(", "-size", f"{WIDTH}x{SCRIM_HEIGHT}", "gradient:rgba(26,26,24,0)-rgba(26,26,24,0.92)", ")",
            "-gravity", "south", "-geometry", "+0+0", "-composite",
        ]
        if author.strip():
            h = _text(author.upper(), _font(author, serif=False, lang=lang), "rgba(250,247,240,0.86)", 38,
                      author_png, kerning=5, width=OVER_TEXT_WIDTH)
            layers += ["(", str(author_png), ")", "-gravity", "south", "-geometry", f"+0+{bottom}", "-composite"]
            bottom += h + 34
        layers += ["-fill", GOLD, "-draw",
                   f"rectangle {WIDTH // 2 - 48},{HEIGHT - bottom - 5} {WIDTH // 2 + 48},{HEIGHT - bottom}"]
        bottom += 5 + 34
        _text(title, _font(title, serif=True, lang=lang), PAPER, int(_title_pointsize(title) * 0.9), title_png,
              max_height=TITLE_MAX_HEIGHT, width=OVER_TEXT_WIDTH)
        layers += ["(", str(title_png), ")", "-gravity", "south", "-geometry", f"+0+{bottom}", "-composite"]
        _run([*_art(src, art), *layers, *_jpeg(dest)])


def thumbnail(src: Path, dest: Path, width: int = 600) -> None:
    """List/detail size for the app and web; the full size goes inside the EPUB."""
    _run([str(src), "-resize", f"{width}x", "-strip", "-quality", "85", "-sampling-factor", "4:2:0",
          "-define", "jpeg:dct-method=integer", str(dest)])


def render(title: str, author: str, dest: Path, lang: str = "") -> None:
    title_font, author_font = _font(title, serif=True, lang=lang), _font(author, serif=False, lang=lang)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        title_png = Path(tmp) / "title.png"
        # Size by length; if the wrapped title is still too tall, let caption: fit it.
        _run([
            "-background", "none", "-fill", INK, "-font", str(title_font),
            "-pointsize", str(_title_pointsize(title)), "-interline-spacing", "-6",
            "-size", f"{TEXT_WIDTH}x", "-gravity", "center", f"caption:{_caption(title)}", str(title_png),
        ])
        height = int(subprocess.run(
            ["magick", "identify", "-format", "%h", str(title_png)],
            check=True, capture_output=True, text=True,
        ).stdout)
        if height > TITLE_BOX_HEIGHT:
            _run([
                "-background", "none", "-fill", INK, "-font", str(title_font),
                "-interline-spacing", "-6", "-size", f"{TEXT_WIDTH}x{TITLE_BOX_HEIGHT}",
                "-gravity", "center", f"caption:{_caption(title)}", str(title_png),
            ])
        author_layer: list[str] = []
        if author.strip():
            author_png = Path(tmp) / "author.png"
            _run([
                "-background", "none", "-fill", INK_SOFT, "-font", str(author_font),
                "-pointsize", "40", "-kerning", "5", "-size", f"{TEXT_WIDTH}x",
                "-gravity", "center", f"caption:{_caption(author.upper())}", str(author_png),
            ])
            author_layer = [
                "(", str(author_png), ")", "-gravity", "north", "-geometry", "+0+1200", "-composite",
            ]
        _run([
            "-size", f"{WIDTH}x{HEIGHT}", f"xc:{PAPER}",
            # Frame: thin border-colored rule, like a book's inner margin.
            "-fill", "none", "-stroke", BORDER, "-strokewidth", "4",
            "-draw", f"rectangle 56,56 {WIDTH - 57},{HEIGHT - 57}",
            "-stroke", "none",
            # Title block, vertically centered in the upper area.
            "(", str(title_png), "-background", "none", "-gravity", "center",
            "-extent", f"{TEXT_WIDTH}x{TITLE_BOX_HEIGHT}", ")",
            "-gravity", "north", "-geometry", "+0+300", "-composite",
            # Gold rule (decorative only, never text — DESIGN.md §3).
            "-fill", GOLD, "-draw", f"rectangle {WIDTH // 2 - 48},1132 {WIDTH // 2 + 48},1137",
            *author_layer,
            "-strip", "-quality", "88", "-sampling-factor", "4:2:0",
            "-define", "jpeg:dct-method=integer", str(dest),
        ])

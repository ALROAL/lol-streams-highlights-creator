"""YouTube thumbnails: the champion's splash art with the streamer's name as the headline,
and the game at a glance: champion, runes, summoner spells, lane and opponent, final
build, KDA and result."""

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from highlights.video.cards import short_date

SIZE = (1280, 720)
MARGIN = 44
GOLD = (200, 170, 110)
WHITE = (245, 245, 245)
WIN = (90, 210, 130)
LOSS = (235, 80, 80)
SLOT_FILL = (16, 20, 28, 235)


@dataclass(frozen=True)
class ThumbnailInfo:
    streamer: str
    champion: str  # display name, e.g. "Cho'Gath"
    splash: Path
    day: date
    kda: str  # "12 / 3 / 7"
    win: bool
    position: str = ""  # "MID"
    position_icon: Path | None = None
    enemy: str | None = None
    enemy_icon: Path | None = None
    keystone: Path | None = None
    secondary_tree: Path | None = None
    spells: tuple[Path, ...] = ()
    items: tuple[Path | None, ...] = field(default_factory=tuple)  # trinket last
    patch: str = ""


def _font(path: Path, size: int, text: str = "", max_width: int = 10_000) -> ImageFont.FreeTypeFont:
    """The font at `size`, or smaller if the text wouldn't fit."""
    while True:
        font = ImageFont.truetype(str(path), size)
        if not text or font.getlength(text) <= max_width or size <= 16:
            return font
        size -= 4


def _icon(path: Path, size: int) -> Image.Image:
    return Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)


def _framed(canvas: Image.Image, path: Path | None, xy: tuple[int, int], size: int, color) -> None:
    """A square icon with a thin frame; an empty dark slot if there is no icon."""
    x, y = xy
    draw = ImageDraw.Draw(canvas)
    draw.rectangle(
        (x - 3, y - 3, x + size + 2, y + size + 2), fill=SLOT_FILL, outline=color, width=3
    )
    if path is not None:
        canvas.alpha_composite(_icon(path, size), (x, y))


def _shade(size: tuple[int, int]) -> Image.Image:
    """Darkens the left side and the bottom so text and icons stand out from the art."""
    w, h = size
    x = np.linspace(0, 1, w)
    left = np.clip(1 - x / 0.62, 0, 1) ** 1.1 * 225
    y = np.linspace(0, 1, h)
    bottom = np.clip((y - 0.72) / 0.28, 0, 1) * 210
    alpha = np.maximum(left[None, :], bottom[:, None]).astype(np.uint8)
    shade = Image.new("RGBA", size, (0, 0, 0, 0))
    shade.putalpha(Image.fromarray(alpha))
    return shade


def make_thumbnail(info: ThumbnailInfo, font: Path, out: Path) -> None:
    """1280x720 JPEG (YouTube allows up to 2 MB)."""
    art = Image.open(info.splash).convert("RGB")
    canvas = ImageOps.fit(art, SIZE, Image.Resampling.LANCZOS, centering=(0.7, 0.4))
    canvas = canvas.convert("RGBA")
    canvas.alpha_composite(_shade(SIZE))
    draw = ImageDraw.Draw(canvas)

    # Headline: the streamer, then the champion and what this is.
    name = info.streamer.upper()
    f = _font(font, 124, name, 760)
    draw.text((MARGIN, 30), name, font=f, fill=WHITE, stroke_width=7, stroke_fill="black")
    y = 30 + f.getbbox(name)[3] + 14
    champ = info.champion.upper()
    f = _font(font, 62, champ, 720)
    draw.text((MARGIN + 4, y), champ, font=f, fill=GOLD, stroke_width=4, stroke_fill="black")
    y += f.getbbox(champ)[3] + 14
    sub = f"STREAM HIGHLIGHTS  •  {short_date(info.day)}"
    f = _font(font, 30, sub, 720)
    draw.text((MARGIN + 6, y), sub, font=f, fill=WHITE, stroke_width=3, stroke_fill="black")
    if info.patch:
        f = _font(font, 26)
        draw.text(
            (SIZE[0] - 30, 26),
            f"PATCH {info.patch}",
            font=f,
            fill=WHITE,
            anchor="ra",
            stroke_width=3,
            stroke_fill="black",
        )

    # Runes and summoner spells.
    top = 330
    if info.keystone is not None:
        draw.ellipse(
            (MARGIN - 6, top - 6, MARGIN + 136, top + 136), fill=SLOT_FILL, outline=GOLD, width=3
        )
        canvas.alpha_composite(_icon(info.keystone, 130), (MARGIN, top))
    if info.secondary_tree is not None:
        sx, sy = MARGIN + 96, top + 92
        draw.ellipse((sx - 4, sy - 4, sx + 52, sy + 52), fill=SLOT_FILL, outline=GOLD, width=2)
        canvas.alpha_composite(_icon(info.secondary_tree, 40), (sx + 4, sy + 4))
    for i, spell in enumerate(info.spells[:2]):
        _framed(canvas, spell, (MARGIN + 176, top + 2 + i * 72), 62, GOLD)

    # Lane and opponent.
    lx = MARGIN + 290
    if info.position_icon is not None:
        canvas.alpha_composite(_icon(info.position_icon, 64), (lx, top + 8))
    if info.position:
        f = _font(font, 30)
        draw.text(
            (lx + 32, top + 92),
            info.position,
            font=f,
            fill=WHITE,
            anchor="ma",
            stroke_width=3,
            stroke_fill="black",
        )
    if info.enemy_icon is not None:
        f = _font(font, 44)
        draw.text(
            (lx + 116, top + 66),
            "VS",
            font=f,
            fill=GOLD,
            anchor="mm",
            stroke_width=4,
            stroke_fill="black",
        )
        _framed(canvas, info.enemy_icon, (lx + 160, top + 10), 112, LOSS)

    # Final build, KDA and result.
    slot, gap, by = 78, 10, SIZE[1] - 78 - 34
    for i, item in enumerate(info.items):
        _framed(canvas, item, (MARGIN + i * (slot + gap), by), slot, GOLD)
    kx = MARGIN + max(len(info.items), 6) * (slot + gap) + 24
    f = _font(font, 34)
    result = "VICTORY" if info.win else "DEFEAT"
    draw.text(
        (kx, by - 4),
        result,
        font=f,
        fill=WIN if info.win else LOSS,
        stroke_width=3,
        stroke_fill="black",
    )
    f = _font(font, 66, info.kda, SIZE[0] - kx - 30)
    draw.text((kx, by + 34), info.kda, font=f, fill=WHITE, stroke_width=5, stroke_fill="black")

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, quality=92)

"""YouTube thumbnails in the title card's look: the channel, the streamer's name as the
headline, the matchup, runes, summoner spells and final build over the champion's splash
art. Nothing that gives the result away (no K/D/A, no victory or defeat)."""

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

from highlights.i18n import channel_name, tr
from highlights.video.cards import (
    GLASS,
    HEX,
    HOT,
    MUTED,
    SHIMMER,
    VOID,
    WHITE,
    Atmosphere,
    Fonts,
    H,
    W,
    _brackets,
    _chamfer,
    _fit,
    _font,
    _grade,
    _neon_line,
    _put,
    _round_icon,
    _shade_left,
    _slot,
    _text,
    _width,
    short_date,
)

SIZE = (1280, 720)  # drawn at the cards' 1920x1080, then scaled down
M = 96  # left margin
TINT = 0.14  # how far the art is pulled towards the Shimmer grade (the title card is 1)
ART_RIGHT = W - 380  # text stays left of this, over the shaded side


@dataclass(frozen=True)
class ThumbnailInfo:
    streamer: str
    champion: str  # display name, e.g. "Cho'Gath"
    splash: Path
    day: date
    patch: str = ""
    position: str = ""  # "MID"
    champion_icon: Path | None = None
    enemy: str | None = None
    enemy_icon: Path | None = None
    logo: Path | None = None  # the channel's picture
    keystone: Path | None = None
    secondary_tree: Path | None = None
    spells: tuple[Path, ...] = ()
    items: tuple[Path | None, ...] = field(default_factory=tuple)  # trinket last


def _art(splash: Path) -> Image.Image:
    """The splash art in its own colours, only nudged towards the channel's purple."""
    art = ImageOps.fit(
        Image.open(splash).convert("RGB"), (W, H), Image.Resampling.LANCZOS, centering=(0.7, 0.38)
    )
    return ImageEnhance.Color(Image.blend(art, _grade(art, 1.0), TINT)).enhance(1.08)


def _finish(img: Image.Image) -> Image.Image:
    """Vignette and a little grain (no scanlines: they turn to moiré when scaled down)."""
    y = np.linspace(-1, 1, H, dtype=np.float32)[:, None]
    x = np.linspace(-1, 1, W, dtype=np.float32)[None, :]
    vignette = np.clip(1.08 - 0.42 * (x**2 * 0.75 + y**2 * 1.1), 0.4, 1.0)[..., None]
    grain = np.random.default_rng(3).normal(0, 4, (H, W, 1)).astype(np.float32)
    out = np.asarray(img.convert("RGB"), np.float32) * vignette + grain
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


def _shadowed(text: str, font, fill, spacing: float = 0) -> tuple[Image.Image, int]:
    """Text with a soft dark halo, so it reads over bright art too."""
    return _text(text, font, fill, glow=VOID, radius=10, strength=2.2, spacing=spacing)


def _put_centred(
    img: Image.Image, text: str, font, fill, x: float, cy: float, spacing: float = 0
) -> float:
    """The text with its left edge at x and its letters centred on cy. Returns its width."""
    layer, pad = _shadowed(text, font, fill, spacing)
    top, bottom = font.getbbox(text)[1::2]
    _put(img, layer, (x - pad, cy - (top + bottom) / 2 - pad))
    return layer.width - 2 * pad


def _label(img: Image.Image, text: str, fonts: Fonts, x: float, y: float) -> None:
    layer, pad = _shadowed(text, _font(str(fonts.mono), 26), MUTED, spacing=4)
    _put(img, layer, (x - pad, y - pad))


def _patch_chip(img: Image.Image, patch: str, fonts: Fonts) -> None:
    """The patch, top right, on a dark chip so it reads over bright art."""
    text = tr("PATCH {patch}").format(patch=patch)
    layer, pad = _text(text, _font(str(fonts.mono), 38), WHITE, spacing=4)
    tw = layer.width - 2 * pad
    x, y = W - M - tw, 78
    chip = Image.new("RGBA", (tw + 44, 66), (0, 0, 0, 0))
    draw = ImageDraw.Draw(chip)
    draw.polygon(_chamfer(tw + 44, 66, 14), fill=(*VOID, 215))
    draw.line([(14, 0), (tw + 43, 0)], fill=(*HEX, 255), width=3)
    _put(img, chip, (x - 22, y - 14))
    _put(img, layer, (x - pad, y - pad))


def make_thumbnail(info: ThumbnailInfo, fonts: Fonts, out: Path) -> None:
    """1280x720 JPEG (YouTube allows up to 2 MB)."""
    f = fonts
    img = Atmosphere(7, motes=110, bokeh=12, haze=0.5).light(_art(info.splash), 0.8)
    img = img.convert("RGBA")
    img.alpha_composite(_shade_left(strength=238, reach=0.72, bottom=150))
    img.alpha_composite(_brackets(HEX, inset=40, arm=70, width=3))

    # The channel, top left; the patch, top right.
    if info.logo:
        _put(img, _round_icon(info.logo, 64, SHIMMER, ring_width=3), (M - 12, 58))
    layer, pad = _text(channel_name().upper(), _font(str(f.bold), 42), WHITE, spacing=6)
    _put(img, layer, (M + 86 - pad, 76 - pad))
    if info.patch:
        _patch_chip(img, info.patch, f)

    # The headline: date, the streamer, the neon line.
    top = 214
    kicker = tr("STREAM HIGHLIGHTS // {day}").format(day=short_date(info.day))
    layer, pad = _shadowed(kicker, _font(str(f.mono), 46), HOT, spacing=6)
    _put(img, layer, (M - pad, top - pad))
    name = info.streamer.upper()
    name_font = _fit(f.title, 292, name, 1200)
    layer, pad = _text(name, name_font, WHITE, glow=SHIMMER, radius=24, strength=1.5)
    name_y = top + 58
    _put(img, layer, (M - pad, name_y - pad))
    line_y = name_y + name_font.getbbox(name)[3] + 28
    line = _neon_line(max(620, int(_width(name, name_font))), 7, HOT)
    _put(img, line, (M - 18, line_y - 18))

    # The matchup: champion, lane, VS and the lane opponent, centred on the champion's icon.
    row = line_y + 50
    cy = row + 64
    x = M
    _put(img, _slot(info.champion_icon, 128, HOT), (x - 10, row - 10))
    x += 128 + 30
    champ = info.champion.upper()
    x += _put_centred(img, champ, _fit(f.bold, 108, champ, 520), WHITE, x, cy) + 26
    if info.position:
        font = _font(str(f.semi), 42)
        chip_w = round(_width(info.position, font, 3)) + 32
        chip = Image.new("RGBA", (chip_w, 60), (0, 0, 0, 0))
        ImageDraw.Draw(chip).rectangle(
            (0, 0, chip_w - 1, 59), fill=GLASS, outline=(*HEX, 230), width=3
        )
        _put(img, chip, (x, cy - 30))
        _put_centred(img, info.position, font, HEX, x + 16, cy, spacing=3)
        x += chip_w + 34
    if info.enemy:
        x += _put_centred(img, "VS", _font(str(f.mono), 48), MUTED, x, cy, spacing=2) + 28
        if info.enemy_icon:
            _put(img, _slot(info.enemy_icon, 108, HEX), (x - 10, cy - 54 - 10))
            x += 108 + 26
        enemy = info.enemy.upper()
        font = _fit(f.semi, 60, enemy, ART_RIGHT - x)
        if x + _width(enemy, font) <= ART_RIGHT:  # the name only if it fits
            _put_centred(img, enemy, font, MUTED, x, cy)

    # The loadout: keystone and secondary tree, summoner spells, final build.
    y = row + 128 + 92
    x = M
    _label(img, tr("RUNES"), f, x, y - 44)
    if info.keystone:
        _put(img, _round_icon(info.keystone, 96, HOT, ring_width=3), (x - 12, y - 12))
        if info.secondary_tree:
            _put(
                img,
                _round_icon(info.secondary_tree, 40, SHIMMER, pad=8, ring_width=2),
                (x + 62, y + 58),
            )
    x += 96 + 70
    if info.spells:
        _label(img, tr("SPELLS"), f, x, y - 44)
        for spell in info.spells[:2]:
            _put(img, _slot(spell, 84, HEX, pad=8), (x - 8, y + 6 - 8))
            x += 84 + 12
        x += 50
    if any(info.items):
        _label(img, tr("BUILD"), f, x, y - 44)
        for i, item in enumerate(info.items):
            if i == len(info.items) - 1:
                x += 14  # the trinket sits apart
            _put(img, _slot(item, 88, SHIMMER, pad=8), (x - 8, y + 4 - 8))
            x += 88 + 12

    out.parent.mkdir(parents=True, exist_ok=True)
    _finish(img).resize(SIZE, Image.Resampling.LANCZOS).save(out, quality=90)

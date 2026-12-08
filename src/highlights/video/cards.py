"""Animated cards for the videos, in the channel's look: Arcane's Shimmer (glowing purple
in a dark haze) with a cyberpunk HUD (neon lines, glitches, scanlines, film grain).

- The title card comes after the opening moment: streamer, champion, matchup, date.
- The end card shows the game's final numbers and build, and leaves room on the right
  for YouTube's end screen elements (a video and the subscribe button).

Frames are drawn with Pillow and NumPy and piped to ffmpeg. The cards have no sound of
their own: the render lays the game's sound under them.
"""

from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

W, H = 1920, 1080
FPS = 30  # the render brings them to 60; nothing here moves fast enough to need more
M = 110  # left margin

VOID = (7, 5, 16)
INDIGO = (34, 20, 74)
SHIMMER = (176, 84, 255)
HOT = (255, 86, 214)
HEX = (86, 200, 255)
LIME = (200, 245, 60)
WHITE = (246, 242, 255)
MUTED = (166, 156, 204)
GLASS = (12, 9, 28, 196)


class CardError(Exception):
    pass


@dataclass(frozen=True)
class Fonts:
    title: Path  # Friz Quadrata, League's own lettering: names and the result
    bold: Path  # Chakra Petch
    semi: Path
    mono: Path  # Share Tech Mono: the HUD

    @classmethod
    def in_assets(cls, assets: Path) -> Fonts:
        return cls(
            assets / "Friz Quadrata Bold BT.ttf",
            assets / "fonts" / "ChakraPetch-Bold.ttf",
            assets / "fonts" / "ChakraPetch-SemiBold.ttf",
            assets / "fonts" / "ShareTechMono-Regular.ttf",
        )


@dataclass(frozen=True)
class TitleCardInfo:
    streamer: str
    champion: str  # display name
    position: str  # "ADC"
    splash: Path
    day: date
    patch: str
    queue: str
    champion_icon: Path | None = None
    enemy: str | None = None
    enemy_icon: Path | None = None
    logo: Path | None = None  # the channel's picture
    keystone: Path | None = None
    keystone_name: str | None = None
    secondary_tree: Path | None = None
    trees: tuple[str, ...] = ()  # primary and secondary rune trees, by name
    spells: tuple[Path, ...] = ()
    spell_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class EndCardInfo:
    streamer: str
    champion: str
    position: str
    splash: Path
    win: bool
    kills: int
    deaths: int
    assists: int
    cs: int
    damage: int
    gold: int
    vision: int
    duration_s: int
    kill_share: float | None = None  # 0-1
    enemy: str | None = None
    items: tuple[Path | None, ...] = field(default_factory=tuple)  # trinket last
    keystone: Path | None = None
    secondary_tree: Path | None = None
    spells: tuple[Path, ...] = ()
    logo: Path | None = None


# -- small helpers -----------------------------------------------------------------


def _clamp(x: float) -> float:
    return min(1.0, max(0.0, x))


def _ramp(t: float, start: float, length: float) -> float:
    return _clamp((t - start) / length) if length > 0 else float(t >= start)


def _ease(x: float) -> float:
    """Ease-out cubic."""
    x = _clamp(x)
    return 1 - (1 - x) ** 3


@lru_cache(maxsize=64)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def _fit(
    path: Path, size: int, text: str, max_width: float, spacing: float = 0
) -> ImageFont.FreeTypeFont:
    """The font at `size`, or smaller if the text wouldn't fit."""
    while size > 18 and _width(text, _font(str(path), size), spacing) > max_width:
        size -= 4
    return _font(str(path), size)


def _width(text: str, font: ImageFont.FreeTypeFont, spacing: float = 0) -> float:
    if not spacing:
        return font.getlength(text)
    return sum(font.getlength(c) for c in text) + spacing * max(0, len(text) - 1)


def _text(
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
    *,
    glow: tuple[int, int, int] | None = None,
    radius: int = 14,
    strength: float = 1.6,
    spacing: float = 0,
) -> tuple[Image.Image, int]:
    """Text on a transparent layer, with an optional glow. Returns the layer and its
    padding: draw it at (x - pad, y - pad) to put the text at (x, y)."""
    pad = radius * 3 if glow else 2
    ascent, descent = font.getmetrics()
    w = math.ceil(_width(text, font, spacing)) + 2 * pad
    h = ascent + descent + 2 * pad
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if spacing:
        x = float(pad)
        for c in text:
            draw.text((x, pad), c, font=font, fill=fill)
            x += font.getlength(c) + spacing
    else:
        draw.text((pad, pad), text, font=font, fill=fill)
    if glow:
        halo = layer.getchannel("A").filter(ImageFilter.GaussianBlur(radius))
        halo = halo.point(lambda v: min(255, int(v * strength)))
        under = Image.new("RGBA", layer.size, (*glow, 0))
        under.putalpha(halo)
        layer = Image.alpha_composite(under, layer)
    return layer, pad


def _faded(layer: Image.Image, alpha: float) -> Image.Image:
    if alpha >= 0.999:
        return layer
    out = layer.copy()
    out.putalpha(layer.getchannel("A").point([int(v * alpha) for v in range(256)]))
    return out


def _put(
    canvas: Image.Image, layer: Image.Image, xy: tuple[float, float], alpha: float = 1.0
) -> None:
    """alpha_composite that accepts positions partly outside the canvas."""
    if alpha <= 0.001:
        return
    x, y = round(xy[0]), round(xy[1])
    if x >= canvas.width or y >= canvas.height:
        return
    if x < 0 or y < 0:
        layer = layer.crop((max(0, -x), max(0, -y), layer.width, layer.height))
        x, y = max(0, x), max(0, y)
    canvas.alpha_composite(_faded(layer, alpha), (x, y))


def _chamfer(w: int, h: int, cut: int) -> list[tuple[int, int]]:
    """A rectangle with its top-left and bottom-right corners cut off."""
    return [(cut, 0), (w - 1, 0), (w - 1, h - 1 - cut), (w - 1 - cut, h - 1), (0, h - 1), (0, cut)]


def _glow_outline(size: tuple[int, int], points, color, width: int, radius: int = 6) -> Image.Image:
    line = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(line).line([*points, points[0]], fill=(*color, 255), width=width, joint="curve")
    halo = (
        line.getchannel("A")
        .filter(ImageFilter.GaussianBlur(radius))
        .point(lambda v: min(255, v * 2))
    )
    under = Image.new("RGBA", size, (*color, 0))
    under.putalpha(halo)
    return Image.alpha_composite(under, line)


def _slot(icon: Path | None, size: int, color, pad: int = 10) -> Image.Image:
    """An icon in a chamfered neon frame (an empty slot without one)."""
    s = size + 2 * pad
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    shape = _chamfer(size, size, size // 6)
    inner = [(x + pad, y + pad) for x, y in shape]
    ImageDraw.Draw(layer).polygon(inner, fill=GLASS)
    if icon is not None and icon.exists():
        art = Image.open(icon).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).polygon(shape, fill=255)
        art.putalpha(ImageChops.multiply(art.getchannel("A"), mask))
        layer.alpha_composite(art, (pad, pad))
    layer.alpha_composite(_glow_outline((s, s), inner, color, 3, radius=5))
    return layer


def _round_icon(
    path: Path | None, size: int, ring, pad: int = 12, ring_width: int = 4
) -> Image.Image:
    s = size + 2 * pad
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    if path is not None and path.exists():
        art = ImageOps.fit(Image.open(path).convert("RGBA"), (size, size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        art.putalpha(mask)
        layer.alpha_composite(art, (pad, pad))
    ring_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(ring_layer).ellipse(
        (pad - 2, pad - 2, pad + size + 1, pad + size + 1), outline=(*ring, 255), width=ring_width
    )
    halo = (
        ring_layer.getchannel("A")
        .filter(ImageFilter.GaussianBlur(6))
        .point(lambda v: min(255, v * 2))
    )
    under = Image.new("RGBA", (s, s), (*ring, 0))
    under.putalpha(halo)
    layer.alpha_composite(Image.alpha_composite(under, ring_layer))
    return layer


def _neon_line(length: int, thickness: int, color) -> Image.Image:
    pad = 18
    layer = Image.new("RGBA", (length + 2 * pad, thickness + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(layer).rectangle(
        (pad, pad, pad + length - 1, pad + thickness - 1), fill=(*color, 255)
    )
    halo = (
        layer.getchannel("A").filter(ImageFilter.GaussianBlur(7)).point(lambda v: min(255, v * 2))
    )
    under = Image.new("RGBA", layer.size, (*color, 0))
    under.putalpha(halo)
    return Image.alpha_composite(under, layer)


def _brackets(color, inset: int = 46, arm: int = 64, width: int = 2) -> Image.Image:
    """HUD corner brackets around the frame."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    c = (*color, 200)
    x0, y0, x1, y1 = inset, inset, W - inset, H - inset
    for (x, y), (dx, dy) in (
        ((x0, y0), (1, 1)),
        ((x1, y0), (-1, 1)),
        ((x0, y1), (1, -1)),
        ((x1, y1), (-1, -1)),
    ):
        d.line([(x, y + dy * arm), (x, y), (x + dx * arm, y)], fill=c, width=width)
        d.rectangle((x + dx * 10 - 2, y + dy * 10 - 2, x + dx * 10 + 2, y + dy * 10 + 2), fill=c)
    return layer


def _panel(w: int, h: int, border=SHIMMER, accent=HOT) -> Image.Image:
    """A dark glass panel with chamfered corners and neon accents."""
    pad = 16
    layer = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
    shape = [(x + pad, y + pad) for x, y in _chamfer(w, h, 26)]
    ImageDraw.Draw(layer).polygon(shape, fill=GLASS)
    outline = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    ImageDraw.Draw(outline).line([*shape, shape[0]], fill=(*border, 120), width=2)
    layer.alpha_composite(outline)
    d = ImageDraw.Draw(layer)
    d.line([(pad + 26, pad), (pad + 150, pad)], fill=(*accent, 255), width=4)
    d.line(
        [(pad + w - 1, pad + h - 120), (pad + w - 1, pad + h - 27)], fill=(*accent, 255), width=4
    )
    return layer


# -- the look shared by both cards --------------------------------------------------


def _grade(img: Image.Image, darkness: float) -> Image.Image:
    """Shimmer grade: the art pulled towards indigo shadows and glowing purple highlights."""
    a = np.asarray(img, dtype=np.float32) / 255
    lum = a @ np.array([0.299, 0.587, 0.114], np.float32)
    stops = np.array([VOID, INDIGO, SHIMMER, (240, 206, 255)], np.float32) / 255
    where = np.array([0.0, 0.32, 0.78, 1.0], np.float32)
    duo = np.stack([np.interp(lum, where, stops[:, c]) for c in range(3)], axis=-1)
    cooled = a * np.array([0.78, 0.74, 1.0], np.float32)
    out = (duo * 0.64 + cooled * 0.36) * darkness
    return Image.fromarray(np.clip(out * 255, 0, 255).astype(np.uint8))


class Backdrop:
    """The graded splash art, framed with a slow push-in."""

    def __init__(
        self, splash: Path, centering: tuple[float, float], darkness: float, zoom: float = 1.1
    ):
        art = Image.open(splash).convert("RGB")
        size = (round(W * zoom), round(H * zoom))
        self.image = _grade(
            ImageOps.fit(art, size, Image.Resampling.LANCZOS, centering=centering), darkness
        )

    def frame(self, progress: float) -> Image.Image:
        bw, bh = self.image.size
        scale = 1 - (1 - W / bw) * _clamp(progress)  # all of the image -> a W x H window
        cw, ch = bw * scale, bh * scale
        x0, y0 = (bw - cw) * 0.55, (bh - ch) * 0.45
        return self.image.resize((W, H), Image.Resampling.BILINEAR, box=(x0, y0, x0 + cw, y0 + ch))


class Atmosphere:
    """Haze, drifting Shimmer motes and out-of-focus bokeh, then scanlines, vignette and
    grain over everything."""

    def __init__(self, seed: int, motes: int = 170, bokeh: int = 16):
        rng = np.random.default_rng(seed)
        self.rng = rng
        # Haze: smooth noise, wider than the frame so it can drift.
        noise = np.zeros((H // 4, W // 2), np.float32)
        for cells, weight in (((9, 22), 1.0), ((27, 66), 0.45)):
            coarse = Image.fromarray((rng.random(cells) * 255).astype(np.uint8))
            noise += (
                np.asarray(coarse.resize((W // 2, H // 4), Image.Resampling.BICUBIC), np.float32)
                / 255
                * weight
            )
        noise = np.clip((noise / 1.45 - 0.35) / 0.65, 0, 1) ** 2.2
        haze = (
            noise[..., None] * (np.array(SHIMMER, np.float32) * 0.42)
            + noise[..., None] ** 3 * np.array(HEX, np.float32) * 0.25
        )
        haze_img = Image.fromarray(np.clip(haze, 0, 255).astype(np.uint8))
        self.haze = haze_img.resize((W * 2, H), Image.Resampling.BICUBIC).filter(
            ImageFilter.GaussianBlur(18)
        )
        # Motes: x, y, radius, speeds, twinkle, colour.
        n = motes
        self.mx = rng.uniform(0, W, n)
        self.my = rng.uniform(0, H, n)
        self.mr = rng.choice(
            [1.0, 1.5, 2.0, 2.5, 3.5, 5.0], n, p=[0.28, 0.24, 0.2, 0.14, 0.1, 0.04]
        )
        self.mvy = -rng.uniform(14, 70, n)
        self.msway = rng.uniform(4, 22, n)
        self.mphase = rng.uniform(0, 2 * math.pi, n)
        self.mfreq = rng.uniform(0.3, 1.4, n)
        palette = np.array([SHIMMER, HOT, (226, 180, 255), HEX], np.float32)
        self.mcolor = palette[rng.choice(4, n, p=[0.45, 0.25, 0.2, 0.1])]
        # Bokeh: big soft discs, slow.
        b = bokeh
        self.bx = rng.uniform(0, W, b)
        self.by = rng.uniform(0, H, b)
        self.br = rng.uniform(22, 80, b)
        self.bvy = -rng.uniform(4, 16, b)
        self.bcolor = palette[rng.choice(4, b, p=[0.5, 0.3, 0.1, 0.1])] * rng.uniform(
            0.12, 0.3, (b, 1)
        )
        # Scanlines and vignette, as one multiplier.
        y = np.linspace(-1, 1, H, dtype=np.float32)[:, None]
        x = np.linspace(-1, 1, W, dtype=np.float32)[None, :]
        vignette = np.clip(1.08 - 0.42 * (x**2 * 0.75 + y**2 * 1.1), 0.35, 1.0)
        scan = np.where(np.arange(H) % 3 == 0, 0.9, 1.0).astype(np.float32)[:, None]
        self.multiply = (vignette * scan)[..., None]
        self.grain = [rng.normal(0, 7.5, (H, W, 1)).astype(np.float32) for _ in range(6)]

    def light(self, img: Image.Image, t: float) -> Image.Image:
        """Haze, motes and bokeh, added onto the picture (screen blend)."""
        shift = int((t * 38) % (self.haze.width - W))
        img = ImageChops.screen(img, self.haze.crop((shift, 0, shift + W, H)))
        # Motes at half size, glowing.
        small = Image.new("RGB", (W // 2, H // 2))
        d = ImageDraw.Draw(small)
        ys = (self.my + self.mvy * t) % (H + 60) - 30
        xs = self.mx + np.sin(self.mphase + t * self.mfreq) * self.msway
        bright = 0.5 + 0.5 * np.sin(self.mphase * 3 + t * self.mfreq * 4)
        for x, y, r, c, k in zip(xs, ys, self.mr, self.mcolor, bright, strict=True):
            col = tuple(int(v) for v in c * (0.35 + 0.65 * k))
            rr = r / 2
            d.ellipse((x / 2 - rr, y / 2 - rr, x / 2 + rr, y / 2 + rr), fill=col)
        glow = small.filter(ImageFilter.GaussianBlur(5))
        motes = ImageChops.add(ImageChops.add(small, glow), glow)
        # Bokeh at quarter size, very soft.
        tiny = Image.new("RGB", (W // 4, H // 4))
        d = ImageDraw.Draw(tiny)
        bys = (self.by + self.bvy * t) % (H + 200) - 100
        for x, y, r, c in zip(self.bx, bys, self.br, self.bcolor, strict=True):
            d.ellipse(
                (x / 4 - r / 4, y / 4 - r / 4, x / 4 + r / 4, y / 4 + r / 4),
                fill=tuple(int(v) for v in c),
            )
        bokeh = tiny.filter(ImageFilter.GaussianBlur(3)).resize((W, H), Image.Resampling.BILINEAR)
        lights = ImageChops.add(motes.resize((W, H), Image.Resampling.BILINEAR), bokeh)
        return ImageChops.screen(img, lights)

    def finish(self, frame: np.ndarray, index: int, brightness: float = 1.0) -> np.ndarray:
        """Scanlines, vignette, grain (and a fade, if brightness < 1)."""
        out = (
            frame.astype(np.float32) * (self.multiply * brightness)
            + self.grain[index % len(self.grain)]
        )
        return np.clip(out, 0, 255).astype(np.uint8)

    def glitch(self, frame: np.ndarray, amount: float) -> np.ndarray:
        """Split colour channels and tear horizontal bands sideways."""
        if amount < 0.02:
            return frame
        rng = self.rng
        out = frame.copy()
        dx = round(amount * 16)
        if dx:
            out[..., 0] = np.roll(frame[..., 0], dx, axis=1)
            out[..., 2] = np.roll(frame[..., 2], -dx, axis=1)
        for _ in range(round(2 + amount * 14)):
            y = int(rng.integers(0, H - 8))
            h = int(rng.integers(3, 8 + amount * 80))
            shift = int(rng.integers(-(4 + amount * 160), 5 + amount * 160))
            out[y : y + h] = np.roll(out[y : y + h], shift, axis=1)
            if rng.random() < 0.25:
                tint = np.array(HOT if rng.random() < 0.6 else HEX, np.float32) * 0.22
                band = out[y : y + h].astype(np.float32) * 0.9 + tint
                out[y : y + h] = np.clip(band, 0, 255).astype(np.uint8)
        return out


def _glitch_amount(t: float, length: float, spikes: tuple[float, ...] = ()) -> float:
    """Strong when the card comes in, short spikes now and then, rising at the end."""
    amount = (1 - _ramp(t, 0, 0.38)) ** 2
    for s in spikes:
        if 0 <= t - s < 0.1:
            amount = max(amount, 0.55)
    amount = max(amount, _ramp(t, length - 0.25, 0.25) * 0.5)
    return amount


MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _day(d: date) -> str:
    """DEC 07 2026: reads the same everywhere (07.12 is July 12 in the US)."""
    return f"{MONTHS[d.month - 1]} {d.day:02d} {d.year}"


def _timecode(t: float) -> str:
    frames = round(t * FPS)
    seconds, frame = divmod(frames, FPS)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frame:02d}"


class _Writer:
    """Pipes RGB frames into ffmpeg."""

    def __init__(self, out: Path):
        out.parent.mkdir(parents=True, exist_ok=True)
        self.out = out
        self.proc = subprocess.Popen(
            [
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(out),
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )  # fmt: skip

    def write(self, frame: np.ndarray) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(np.ascontiguousarray(frame).tobytes())

    def close(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        err = self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else ""
        if self.proc.wait() != 0:
            raise CardError(f"ffmpeg couldn't write {self.out.name}: {err.strip()[:300]}")

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait()


class Card:
    seconds: float

    def frame(self, t: float, index: int) -> np.ndarray:
        raise NotImplementedError

    def still(self, t: float) -> Image.Image:
        return Image.fromarray(self.frame(t, round(t * FPS)))

    def write(self, out: Path) -> None:
        writer = _Writer(out)
        try:
            for i in range(round(self.seconds * FPS)):
                writer.write(self.frame(i / FPS, i))
        except BaseException:
            writer.kill()
            out.unlink(missing_ok=True)
            raise
        writer.close()


def _shade_left(strength: float = 235, reach: float = 0.66, bottom: float = 0.0) -> Image.Image:
    """Darkens the left side (and optionally the bottom) so text reads over the art."""
    x = np.linspace(0, 1, W, dtype=np.float32)
    left = np.clip(1 - x / reach, 0, 1) ** 1.3 * strength
    y = np.linspace(0, 1, H, dtype=np.float32)
    low = np.clip((y - 0.7) / 0.3, 0, 1) * bottom
    alpha = np.maximum(left[None, :], low[:, None]).astype(np.uint8)
    layer = Image.new("RGBA", (W, H), (*VOID, 0))
    layer.putalpha(Image.fromarray(alpha))
    return layer


def _vertical(text: str, font: ImageFont.FreeTypeFont, fill) -> Image.Image:
    layer, _ = _text(text, font, fill, spacing=6)
    return layer.rotate(90, expand=True)


# -- title card ------------------------------------------------------------------------


class TitleCard(Card):
    def __init__(self, info: TitleCardInfo, fonts: Fonts, seconds: float = 4.0, seed: int = 7):
        self.info, self.fonts, self.seconds = info, fonts, seconds
        self.back = Backdrop(info.splash, centering=(0.7, 0.38), darkness=0.95)
        self.air = Atmosphere(seed)
        self.shade = _shade_left()
        self.brackets = _brackets(HEX)
        f = fonts

        # Channel, top left.
        self.logo = _round_icon(info.logo, 78, SHIMMER, ring_width=3) if info.logo else None
        self.channel = _text("SHIMMER ADDICT", _font(str(f.bold), 34), WHITE, spacing=5)
        self.tagline = _text(
            "THE BEST FROM LEAGUE OF LEGENDS STREAMS", _font(str(f.mono), 19), MUTED, spacing=2
        )

        # The headline.
        self.kicker = _text(
            f"STREAM HIGHLIGHTS // {_day(info.day)}", _font(str(f.mono), 30), HOT, spacing=5
        )
        name = info.streamer.upper()
        name_font = _fit(f.title, 176, name, 1120)
        self.name = _text(name, name_font, WHITE, glow=SHIMMER, radius=20, strength=1.4)
        self.name_width = _width(name, name_font)
        self.name_height = name_font.getbbox(name)[3]
        self.line = _neon_line(max(560, int(self.name_width)), 5, HOT)

        # The matchup.
        self.champ_slot = _slot(info.champion_icon, 104, HOT) if info.champion_icon else None
        champ = info.champion.upper()
        self.champ = _text(champ, _fit(f.bold, 74, champ, 600), WHITE)
        self.position = _text(info.position, _font(str(f.semi), 30), HEX, spacing=3)
        self.vs = _text("VS", _font(str(f.mono), 34), MUTED, spacing=2)
        self.enemy_slot = _slot(info.enemy_icon, 78, HEX) if info.enemy_icon else None
        self.enemy = (
            _text((info.enemy or "").upper(), _font(str(f.semi), 44), MUTED) if info.enemy else None
        )

        # Runes and summoner spells: an icon, a name and what it is underneath.
        name_font, what_font = _font(str(f.semi), 40), _font(str(f.mono), 21)
        self.keystone = _round_icon(info.keystone, 76, HOT, ring_width=3) if info.keystone else None
        self.secondary = (
            _round_icon(info.secondary_tree, 34, SHIMMER, pad=8, ring_width=2)
            if info.secondary_tree
            else None
        )
        self.keystone_name = (
            _text(info.keystone_name.upper(), name_font, WHITE) if info.keystone_name else None
        )
        self.trees = (
            _text("  +  ".join(info.trees).upper(), what_font, MUTED, spacing=3)
            if info.trees
            else None
        )
        self.spells = [_slot(p, 58, HEX, pad=8) for p in info.spells[:2]]
        self.spell_names = (
            _text("  +  ".join(info.spell_names[:2]).upper(), name_font, WHITE)
            if info.spell_names
            else None
        )
        self.spells_what = _text("SUMMONER SPELLS", what_font, MUTED, spacing=3)

        footer = f"PATCH {info.patch}  //  {info.queue.upper()}  //  LIVE ON TWITCH"
        self.footer = _text(footer, _font(str(f.mono), 24), MUTED, spacing=3)
        self.side = _vertical(
            f"ZAUN // UNDERCITY // SHIMMER-{info.patch}", _font(str(f.mono), 18), (*MUTED,)
        )
        self.mono_small = _font(str(f.mono), 22)
        self.rec_dot = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
        ImageDraw.Draw(self.rec_dot).ellipse((12, 12, 24, 24), fill=(*HOT, 255))
        halo = self.rec_dot.getchannel("A").filter(ImageFilter.GaussianBlur(4))
        under = Image.new("RGBA", (36, 36), (*HOT, 0))
        under.putalpha(halo)
        self.rec_dot = Image.alpha_composite(under, self.rec_dot)

    def frame(self, t: float, index: int) -> np.ndarray:
        T = self.seconds
        img = self.air.light(self.back.frame(t / T), t).convert("RGBA")
        img.alpha_composite(self.shade)
        _put(img, self.brackets, (0, 0), _ease(_ramp(t, 0.05, 0.4)))
        _put(img, self.side, (W - 78, (H - self.side.height) // 2), 0.6 * _ease(_ramp(t, 0.3, 0.5)))

        a = _ease(_ramp(t, 0.1, 0.4))
        if self.logo:
            _put(img, self.logo, (M - 12, 64), a)
        layer, pad = self.channel
        _put(img, layer, (M + 100 - pad, 76 - pad), a)
        layer, pad = self.tagline
        _put(img, layer, (M + 102 - pad, 122 - pad), a)

        # Top right: a running timecode and a blinking REC.
        code, pad = _text(f"REC   SA//{_timecode(t)}", self.mono_small, LIME, spacing=2)
        cx = W - M - code.width + pad
        _put(img, code, (cx, 84 - pad), a)
        if int(t * 2) % 2 == 0:
            _put(img, self.rec_dot, (cx - 30, 84 - 9), a)

        top = 352
        k = _ease(_ramp(t, 0.18, 0.45))
        layer, pad = self.kicker
        _put(img, layer, (M - 40 * (1 - k) - pad, top - pad), k)

        k = _ease(_ramp(t, 0.28, 0.55))
        layer, pad = self.name
        name_y = top + 52
        _put(img, layer, (M - 70 * (1 - k) - pad, name_y - pad), k)

        line_y = name_y + self.name_height + 26
        grow = _ease(_ramp(t, 0.55, 0.5))
        if grow > 0:
            visible = 18 + int((self.line.width - 36) * grow)
            _put(img, self.line.crop((0, 0, visible + 18, self.line.height)), (M - 18, line_y - 18))

        k = _ease(_ramp(t, 0.72, 0.5))
        row = line_y + 52
        x = M - 50 * (1 - k)
        if self.champ_slot:
            _put(img, self.champ_slot, (x - 10, row - 10), k)
            x += 104 + 28
        layer, pad = self.champ
        _put(img, layer, (x - pad, row + 4 - pad), k)
        x += layer.width - 2 * pad + 22
        layer, pad = self.position
        chip_w, chip_h = layer.width - 2 * pad + 28, 46
        chip = Image.new("RGBA", (chip_w, chip_h), (0, 0, 0, 0))
        ImageDraw.Draw(chip).rectangle((0, 0, chip_w - 1, chip_h - 1), outline=(*HEX, 220), width=2)
        _put(img, chip, (x, row + 22), k)
        _put(img, layer, (x + 14 - pad, row + 26 - pad), k)
        x += chip_w + 34
        if self.enemy:
            layer, pad = self.vs
            _put(img, layer, (x - pad, row + 26 - pad), k)
            x += layer.width - 2 * pad + 28
            if self.enemy_slot:
                _put(img, self.enemy_slot, (x - 10, row + 3), k)
                x += 78 + 24
            layer, pad = self.enemy
            _put(img, layer, (x - pad, row + 22 - pad), k)

        self._loadout(img, row + 104 + 46, _ease(_ramp(t, 0.95, 0.5)))

        layer, pad = self.footer
        _put(img, layer, (M - pad, H - 112 - pad), _ease(_ramp(t, 1.1, 0.5)))

        frame = np.asarray(img.convert("RGB"))
        frame = self.air.glitch(frame, _glitch_amount(t, T, spikes=(1.9, 3.2)))
        return self.air.finish(frame, index)

    def _loadout(self, img: Image.Image, y: int, k: float) -> None:
        """Keystone (with the secondary tree) and summoner spells, under the matchup."""
        if k <= 0:
            return
        x = M - 50 * (1 - k)
        text_x = x + 104 + 28  # in line with the champion's name
        if self.keystone:
            _put(img, self.keystone, (x + 14 - 12, y - 12), k)
            if self.secondary:
                _put(img, self.secondary, (x + 14 + 50, y + 46), k)
        right = text_x
        if self.keystone_name:
            layer, pad = self.keystone_name
            _put(img, layer, (text_x - pad, y - 2 - pad), k)
            right = max(right, text_x + layer.width - 2 * pad)
        if self.trees:
            layer, pad = self.trees
            _put(img, layer, (text_x - pad, y + 50 - pad), k)
            right = max(right, text_x + layer.width - 2 * pad)
        if not self.spells:
            return
        x = right + 72
        for slot in self.spells:
            _put(img, slot, (x - 8, y + 9 - 8), k)
            x += 58 + 10
        x += 18
        if self.spell_names:
            layer, pad = self.spell_names
            _put(img, layer, (x - pad, y - 2 - pad), k)
        layer, pad = self.spells_what
        _put(img, layer, (x - pad, y + 50 - pad), k)


# -- end card --------------------------------------------------------------------------


def _thousands(n: float) -> str:
    return f"{round(n):,}"


class EndCard(Card):
    def __init__(self, info: EndCardInfo, fonts: Fonts, seconds: float = 9.0, seed: int = 11):
        self.info, self.fonts, self.seconds = info, fonts, seconds
        self.back = Backdrop(info.splash, centering=(0.35, 0.35), darkness=0.62, zoom=1.08)
        self.air = Atmosphere(seed, motes=150)
        self.shade = _shade_left(strength=200, reach=0.7, bottom=120)
        self.brackets = _brackets(HEX)
        f = fonts
        color = HEX if info.win else HOT

        minutes, seconds_ = divmod(info.duration_s, 60)
        self.kicker = _text(
            f"GAME OVER // {minutes}:{seconds_:02d}", _font(str(f.mono), 30), color, spacing=5
        )
        result = "VICTORY" if info.win else "DEFEAT"
        self.result = _text(
            result, _font(str(f.title), 150), WHITE, glow=color, radius=22, strength=1.5
        )
        sub = f"{info.streamer.upper()}  ·  {info.champion.upper()} {info.position}"
        if info.enemy:
            sub += f"  vs  {info.enemy.upper()}"
        self.sub = _text(sub, _fit(f.semi, 40, sub, 1000), MUTED, spacing=1)

        self.panel = _panel(1000, 330)
        self.label_font = _font(str(f.mono), 21)
        self.kda_font = _font(str(f.bold), 92)
        self.kda_width = _width(f"{info.kills} / {info.deaths} / {info.assists}", self.kda_font)
        self.value_font = _font(str(f.bold), 48)
        self.small_font = _font(str(f.mono), 22)
        self.labels = {
            k: _text(k, self.label_font, MUTED, spacing=3)
            for k in ("K / D / A", "CS", "DAMAGE", "GOLD", "KILL SHARE", "VISION")
        }

        self.build_label = _text("FINAL BUILD", self.label_font, MUTED, spacing=3)
        items = list(info.items)
        self.items = [
            _slot(p, 74, SHIMMER if i < len(items) - 1 else HEX) for i, p in enumerate(items)
        ]
        self.keystone = _round_icon(info.keystone, 84, HOT, ring_width=3) if info.keystone else None
        self.secondary = (
            _round_icon(info.secondary_tree, 38, SHIMMER, pad=8, ring_width=2)
            if info.secondary_tree
            else None
        )
        self.spells = [_slot(p, 56, HEX, pad=8) for p in info.spells[:2]]

        self.thanks = _text("THANKS FOR WATCHING", _font(str(f.bold), 40), WHITE, spacing=4)
        self.thanks_sub = _text(
            "LIKE  //  SUBSCRIBE  //  SHIMMER ADDICT", self.small_font, MUTED, spacing=3
        )

        # Room for YouTube's end screen: a video (16:9) and the subscribe button.
        self.watch_label = _text("WATCH NEXT", self.label_font, HEX, spacing=4)
        self.video_box = self._video_box(info.logo)
        self.sub_circle = _round_icon(info.logo, 176, HOT, ring_width=4) if info.logo else None
        self.subscribe = _text(
            "SUBSCRIBE", _font(str(f.bold), 44), WHITE, glow=HOT, radius=12, strength=1.2, spacing=3
        )
        self.subscribe_sub = _text("MORE SHIMMER, EVERY GAME", self.small_font, MUTED, spacing=3)

    def _video_box(self, logo: Path | None) -> Image.Image:
        """Behind YouTube's video element: if none is placed, it still looks intended."""
        w, h, pad = 640, 360, 16
        box = _panel(w, h, border=HEX, accent=SHIMMER)
        if logo:
            mark = _round_icon(logo, 120, SHIMMER, ring_width=3)
            box.alpha_composite(mark, (pad + (w - mark.width) // 2, pad + 70))
        layer, lpad = _text(
            "MORE STREAM HIGHLIGHTS", _font(str(self.fonts.semi), 30), WHITE, spacing=3
        )
        box.alpha_composite(layer, (pad + (w - layer.width) // 2, pad + 236 - lpad))
        return box

    def _stat(
        self, img, label: str, value: str, x: float, y: float, alpha: float, sub: str = ""
    ) -> None:
        layer, pad = self.labels[label]
        _put(img, layer, (x - pad, y - pad), alpha)
        layer, pad = _text(value, self.value_font, WHITE)
        _put(img, layer, (x - pad, y + 28 - pad), alpha)
        if sub:
            layer, pad = _text(sub, self.small_font, LIME, spacing=1)
            _put(img, layer, (x - pad, y + 88 - pad), alpha)

    def frame(self, t: float, index: int) -> np.ndarray:
        T, info = self.seconds, self.info
        img = self.air.light(self.back.frame(t / T), t).convert("RGBA")
        img.alpha_composite(self.shade)
        _put(img, self.brackets, (0, 0), _ease(_ramp(t, 0.05, 0.4)))

        top = 96
        k = _ease(_ramp(t, 0.12, 0.45))
        layer, pad = self.kicker
        _put(img, layer, (M - 40 * (1 - k) - pad, top - pad), k)
        k = _ease(_ramp(t, 0.22, 0.55))
        layer, pad = self.result
        _put(img, layer, (M - 70 * (1 - k) - pad, top + 40 - pad), k)
        k = _ease(_ramp(t, 0.36, 0.5))
        layer, pad = self.sub
        _put(img, layer, (M - pad, top + 222 - pad), k)

        # Numbers, counting up.
        py = 384
        k = _ease(_ramp(t, 0.45, 0.5))
        _put(img, self.panel, (M - 16 - 40 * (1 - k), py - 16), k)
        c = _ease(_ramp(t, 0.7, 1.3))
        x0 = M + 40
        layer, pad = self.labels["K / D / A"]
        _put(img, layer, (x0 - pad, py + 30 - pad), k)
        kda = f"{round(info.kills * c)} / {round(info.deaths * c)} / {round(info.assists * c)}"
        layer, pad = _text(kda, self.kda_font, WHITE, glow=SHIMMER, radius=10, strength=1.1)
        _put(img, layer, (x0 - pad, py + 54 - pad), k)
        ratio = (info.kills + info.assists) / max(1, info.deaths)
        perfect = " (PERFECT)" if info.deaths == 0 else ""
        layer, pad = _text(f"{ratio * c:.2f} KDA{perfect}", self.small_font, LIME, spacing=2)
        _put(img, layer, (x0 + self.kda_width + 36 - pad, py + 118 - pad), k)

        cs_min = info.cs / max(1.0, info.duration_s / 60)
        row = py + 186
        cells = [
            ("CS", str(round(info.cs * c)), f"{cs_min * c:.1f} / MIN"),
            ("DAMAGE", _thousands(info.damage * c), ""),
            ("GOLD", _thousands(info.gold * c), ""),
            (
                ("KILL SHARE", f"{round(info.kill_share * 100 * c)}%", "")
                if info.kill_share is not None
                else ("VISION", str(round(info.vision * c)), "")
            ),
        ]
        for i, (label, value, sub) in enumerate(cells):
            self._stat(img, label, value, x0 + i * 240, row, k, sub)

        # Build, runes and spells.
        by = 786
        k = _ease(_ramp(t, 1.0, 0.4))
        layer, pad = self.build_label
        _put(img, layer, (M - pad, by - pad), k)
        x = M
        for i, slot in enumerate(self.items):
            a = _ease(_ramp(t, 1.05 + i * 0.07, 0.3))
            _put(img, slot, (x - 10, by + 34 - 10 - 14 * (1 - a)), a)
            x += 74 + 14
        x += 26
        a = _ease(_ramp(t, 1.6, 0.4))
        if self.keystone:
            _put(img, self.keystone, (x - 12, by + 30 - 12), a)
            if self.secondary:
                _put(img, self.secondary, (x + 58, by + 82), a)
            x += 84 + 34
        for i, slot in enumerate(self.spells):
            _put(img, slot, (x - 8, by + 34 - 8 + i * 0), a)
            x += 56 + 12

        k = _ease(_ramp(t, 1.8, 0.5))
        layer, pad = self.thanks
        _put(img, layer, (M - pad, H - 150 - pad), k)
        layer, pad = self.thanks_sub
        _put(img, layer, (M - pad, H - 98 - pad), k)

        # End screen zone, right.
        rx = 1196
        k = _ease(_ramp(t, 1.2, 0.6))
        layer, pad = self.watch_label
        _put(img, layer, (rx - pad, 226 - pad), k)
        _put(img, self.video_box, (rx - 16 + 60 * (1 - k), 262 - 16), k)
        k = _ease(_ramp(t, 1.5, 0.6))
        if self.sub_circle:
            _put(img, self.sub_circle, (rx - 12, 690 - 12), k)
        layer, pad = self.subscribe
        _put(img, layer, (rx + 214 - pad, 736 - pad), k)
        layer, pad = self.subscribe_sub
        _put(img, layer, (rx + 218 - pad, 800 - pad), k)

        frame = np.asarray(img.convert("RGB"))
        frame = self.air.glitch(frame, _glitch_amount(t, T + 10, spikes=(3.4, 6.3)))
        fade = 1 - _ramp(t, T - 1.0, 1.0)
        return self.air.finish(frame, index, brightness=fade)

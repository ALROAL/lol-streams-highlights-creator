"""The channel banner, 2560x1440: glowing Shimmer drops on a dark, wet Zaun floor lit by
blue Hextech light, with the channel's name over it, in the look of the video cards
(purple glow, haze, a hex grid, HUD marks, scanlines and grain).

YouTube shows all of it only on TVs. Computers show a 2560x423 band through the middle
and phones only its middle 1546x423, so the name and logo stay in there, and the drops in
focus sit in the band, left and right of them.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from highlights.video.cards import (
    HEX,
    HOT,
    INDIGO,
    LIME,
    MUTED,
    SHIMMER,
    WHITE,
    Fonts,
    _fit,
    _font,
    _neon_line,
    _put,
    _round_icon,
    _text,
    _width,
)

BW, BH = 2560, 1440
SAFE_W, SAFE_H = 1546, 423  # shown on every device
SX0, SY0 = (BW - SAFE_W) // 2, (BH - SAFE_H) // 2
HORIZON_Y = -700.0  # the floor's vanishing line, above the picture
FOCUS_Y, FOCUS_BAND = 775.0, 85.0  # the floor is sharp along this row, and this far around it

# Drops placed by hand (x, y, radius), in focus either side of the name. Drops that
# overlap, or nearly touch, flow into one.
# Right: a big pool with a smaller drop run into it, and beads around.
POOL = [
    (2240, 770, 100), (2355, 805, 56), (2345, 685, 22), (2085, 815, 40), (2440, 760, 30),
    (2490, 830, 20), (2040, 770, 16), (2530, 765, 12), (2190, 880, 12), (2395, 882, 9),
    (2008, 832, 8), (2548, 850, 7), (2275, 862, 6),
]  # fmt: skip
# Left: a smear of spilled Shimmer (made by _smear) with two drops run into its edges, and
# beads flung off it, small to middling.
BEADS = [
    (295, 858, 14), (180, 772, 12),
    (120, 735, 28), (330, 718, 20), (468, 752, 24), (40, 790, 15), (486, 880, 12),
    (240, 915, 11), (395, 906, 8), (95, 912, 7), (262, 696, 6), (420, 690, 5),
]  # fmt: skip
FLOW = 10.0  # px: how far apart drops can be and still flow together; the necks' roundness

Ball = tuple[float, float, float]  # x, y, radius


def _smear() -> list[Ball]:
    """A streak of spilled Shimmer, as one shape: the union of drops along a gentle
    curve, thick in the middle and thin at both ends, with a few bulges."""
    (x0, y0), (x1, y1), (x2, y2) = (60, 858), (250, 765), (440, 826)
    drops = []
    for t in np.linspace(0, 1, 400):  # about a pixel apart: a smooth surface
        x = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * x1 + t**2 * x2
        y = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * y1 + t**2 * y2
        r = 14 + 28 * np.sin(np.pi * t) ** 0.6 * (1 + 0.2 * np.sin(12 * t + 1))
        drops.append((float(x), float(y), float(r)))
    return drops


def _c(rgb) -> np.ndarray:
    return np.array(rgb, np.float32) / 255


def _floor_scale(y):
    """How big things are at row y of the floor (1 at the bottom, smaller further away)."""
    return (np.asarray(y, np.float32) - HORIZON_Y) / (BH - HORIZON_Y)


def _squash(y):
    """Drops further away are seen more from the side: flatter."""
    return 0.62 + 0.3 * _floor_scale(y)


# -- numpy helpers -------------------------------------------------------------------


def _box(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    n = a.shape[axis]
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r + 1, r)
    c = np.cumsum(np.pad(a, pad, mode="edge"), axis=axis, dtype=np.float64)
    hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
    lo = np.take(c, np.arange(n), axis=axis)
    return ((hi - lo) / (2 * r + 1)).astype(np.float32)


def _blur(a: np.ndarray, sx: float, sy: float | None = None) -> np.ndarray:
    """A Gaussian blur (three box blurs each way), with its own strength across and down."""
    sy = sx if sy is None else sy
    for sigma, axis in ((sx, 1), (sy, 0)):
        if sigma < 0.6:
            continue
        r = max(1, round((np.sqrt(4 * sigma * sigma + 1) - 1) / 2))
        for _ in range(3):
            a = _box(a, r, axis)
    return a


def _noise(rng: np.random.Generator, shape: tuple[int, int], cells: tuple[int, int]):
    grid = Image.fromarray(rng.random(cells).astype(np.float32))
    return np.asarray(grid.resize((shape[1], shape[0]), Image.Resampling.BICUBIC), np.float32)


def _fbm(rng, shape: tuple[int, int], cells: tuple[int, int], octaves: int = 4) -> np.ndarray:
    out, total, amp = np.zeros(shape, np.float32), 0.0, 1.0
    for i in range(octaves):
        out += _noise(rng, shape, (cells[0] * 2**i, cells[1] * 2**i)) * amp
        total += amp
        amp *= 0.5
    return out / total


def _sample(tex: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Bilinear lookup of a 2-D texture at (u, v), clamped to its edges."""
    th, tw = tex.shape
    u = np.clip(u, 0, tw - 1.001)
    v = np.clip(v, 0, th - 1.001)
    x0, y0 = u.astype(np.int32), v.astype(np.int32)
    fx, fy = u - x0, v - y0
    top = tex[y0, x0] * (1 - fx) + tex[y0, x0 + 1] * fx
    low = tex[y0 + 1, x0] * (1 - fx) + tex[y0 + 1, x0 + 1] * fx
    return top * (1 - fy) + low * fy


def _smooth(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - edge0) / (edge1 - edge0), 0, 1)
    return t * t * (3 - 2 * t)


def _norm(*v: float) -> np.ndarray:
    a = np.array(v, np.float32)
    return a / np.linalg.norm(a)


# -- the picture ---------------------------------------------------------------------


def _floor(rng, X: np.ndarray, Y: np.ndarray) -> np.ndarray:
    """Dark wet stone with a worn hex grid, in perspective, catching blue and purple light."""
    s = _floor_scale(Y)
    k = 0.45  # texture pixels per screen pixel at the bottom row
    U = (X - BW / 2) / s * k + 1800
    V = (BH - HORIZON_Y) / s * k - 900
    grit = _sample(_fbm(rng, (2100, 3600), (60, 100)), U, V)
    stains = _sample(_fbm(rng, (2100, 3600), (6, 10), octaves=3), U, V)
    wet = _smooth(0.42, 0.68, stains)

    tone = np.clip(grit, 0, 1)[..., None] ** 1.4
    floor = (_c((9, 7, 19)) * (1 - tone) + _c((34, 25, 62)) * tone) * (0.72 + 0.5 * stains)[
        ..., None
    ]
    shine = (0.3 + 0.7 * wet) * (0.55 + 0.9 * grit)
    # Blue Hextech light from the back left, stretched towards us on the wet floor.
    blue = np.exp(-(((X - 620) / 560) ** 2) - ((Y - 360) / 560) ** 2) * 0.75
    blue += np.exp(-(((X - 640) / 250) ** 2)) * np.clip(1 - (Y - 150) / 1350, 0, 1) * 0.35
    # Purple from the right, where the big cluster glows.
    purple = np.exp(-(((X - 2150) / 650) ** 2) - ((Y - 600) / 500) ** 2) * 0.45
    floor += (blue * shine)[..., None] * _c(HEX) * 0.5
    floor += (purple * shine)[..., None] * (_c(SHIMMER) * 0.6 + _c(HOT) * 0.2) * 0.6

    # Hex grid (pointy hexagons) in floor coordinates, worn away in places.
    cell = 70.0
    px, py = U / cell, V / cell
    ax, ay = np.mod(px, 1.0) - 0.5, np.mod(py, 1.732) - 0.866
    bx, by = np.mod(px - 0.5, 1.0) - 0.5, np.mod(py - 0.866, 1.732) - 0.866
    near_a = ax * ax + ay * ay < bx * bx + by * by
    gx, gy = np.abs(np.where(near_a, ax, bx)), np.abs(np.where(near_a, ay, by))
    edge = 0.5 - np.maximum(gx * 0.5 + gy * 0.866, gx)
    width = 0.012 / s  # about the same number of pixels near and far
    lines = np.clip(1 - edge / width, 0, 1) * _smooth(0.35, 0.65, grit) * (0.35 + 0.65 * s)
    floor += lines[..., None] * (_c(HEX) * 0.09 + _c(SHIMMER) * 0.05)
    return floor.astype(np.float32)


def _drops(rng) -> list[list[Ball]]:
    """Every shape of liquid: most are one drop, the smear is many."""
    placed = [(float(x), float(y), float(r)) for x, y, r in POOL + BEADS]
    smear = _smear()
    shapes = [[b] for b in placed] + [smear]

    def outside_name(x: float, y: float) -> bool:
        """Not over the name, nor on or right next to a placed drop (it would dent it)."""
        if SX0 - 30 < x < SX0 + SAFE_W + 30 and SY0 - 20 < y < SY0 + SAFE_H + 20:
            return False
        return all(
            np.hypot(x - cx, (y - cy) / float(_squash(cy))) > cr + 4 * FLOW
            for cx, cy, cr in placed + smear
        )

    def scatter(n, y_range, r_range, keep=outside_name):
        count = 0
        while count < n:
            x, y = rng.uniform(-40, BW + 40), rng.uniform(*y_range)
            if keep(x, y):
                shapes.append([(x, y, rng.uniform(*r_range) * float(_floor_scale(y)))])
                count += 1

    scatter(16, (40, 470), (22, 60))  # far away: soft
    scatter(26, (470, 1100), (10, 42))  # around the name
    scatter(380, (0, BH), (1.6, 5.0))  # spray
    # Close to us, very out of focus.
    for x, y, r in ((120, 1290, 170), (560, 1420, 120), (2440, 1300, 190), (1990, 1430, 110),
                    (1330, 1520, 150), (870, 1240, 60), (1750, 1220, 70)):  # fmt: skip
        shapes.append([(x, y, r)])
    return shapes


def _shimmer(shapes: list[list[Ball]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The liquid, lit like it glows. A point's depth inside it is the smooth minimum of
    its distances to the shapes' edges, so shapes that touch flow into one with a rounded
    neck. Within a shape (a union of drops) it's the plain minimum: a streak of drops
    becomes one rounded ridge. Returns colour, coverage and thickness (0-1)."""
    total = np.zeros((BH, BW), np.float32)  # sum of exp(-distance to a shape's edge / FLOW)
    radius = np.zeros((BH, BW), np.float32)  # the same, weighting the nearest drop's radius
    for balls in shapes:
        margin = 6 * FLOW
        x0 = max(0, int(min(x - r - margin for x, _, r in balls)))
        x1 = min(BW, int(max(x + r + margin for x, _, r in balls)) + 2)
        y0 = max(0, int(min(y - (r + margin) * float(_squash(y)) for _, y, r in balls)))
        y1 = min(BH, int(max(y + (r + margin) * float(_squash(y)) for _, y, r in balls)) + 2)
        if x0 >= x1 or y0 >= y1:
            continue
        edge = np.full((y1 - y0, x1 - x0), np.inf, np.float32)  # distance to the edge, px
        size = np.zeros_like(edge)
        for x, y, r in balls:
            dx = (np.arange(x0, x1, dtype=np.float32) - x)[None, :]
            dy = ((np.arange(y0, y1, dtype=np.float32) - y) / float(_squash(y)))[:, None]
            d = np.sqrt(dx * dx + dy * dy) - r
            nearer = d < edge
            edge = np.where(nearer, d, edge)
            size = np.where(nearer, r, size)
        w = np.exp(-np.minimum(edge, 60 * FLOW) / FLOW)
        total[y0:y1, x0:x1] += w
        radius[y0:y1, x0:x1] += w * size

    some = total > 0
    depth = np.where(some, FLOW * np.log(np.maximum(total, 1e-30)), -1e3)  # px inside the edge
    r_local = np.where(some, radius / np.maximum(total, 1e-30), 1.0)
    alpha = np.clip(depth * 0.85 + 0.5, 0, 1)
    # A drop's dome: sqrt(r^2 - d^2), written with the depth s = r - d.
    s = np.clip(depth, 0, r_local)
    z = np.sqrt(np.clip(2 * r_local * s - s * s, 0, None))
    h = z / r_local

    gy, gx = np.gradient(z)
    inv = 1 / np.sqrt(gx * gx + gy * gy + 1)
    nx, ny, nz = -gx * inv, -gy * inv, inv
    side = np.sqrt(nx * nx + ny * ny) + 1e-6

    # Deep violet where the liquid is thin, glowing Shimmer purple where it's thick.
    thick = h[..., None] ** 0.9
    body = _c((34, 4, 72)) * (1 - thick) + _c(SHIMMER) * 0.78 * thick
    body = body * (0.4 + 0.7 * _smooth(0, 0.55, h))[..., None] + _c(HOT) * 0.22 * thick**3
    # Light through the drop gathers inside its lower rim.
    down = np.clip((nx * 0.35 + ny * 0.94) / side, 0, 1) ** 2
    caustic = (down * np.clip(np.sin(np.pi * h), 0, 1) ** 1.5 * 0.85)[..., None]
    color = body + caustic * (_c(HOT) * 0.75 + 0.12)
    # The edges mirror the room: blue on the side of the Hextech light.
    fresnel = (1 - nz) ** 2.5
    facing = np.clip(-(nx * 0.7 + ny * 0.7) / side, 0, 1)
    color += (fresnel * 0.6)[..., None] * (_c(HEX) * facing[..., None] + _c(SHIMMER) * 0.3)
    for light, power, strength, tint in (
        (_norm(-0.5, -0.65, 0.57), 160, 2.6, (0.88, 0.95, 1.0)),  # the Hextech lamp
        (_norm(-0.5, -0.65, 0.57), 14, 0.16, (0.55, 0.8, 1.0)),  # its soft sheen
        (_norm(0.7, -0.3, 0.65), 60, 0.7, (1.0, 0.55, 0.95)),
    ):
        half = _norm(*(light + np.array([0, 0, 1], np.float32)))
        spec = np.clip(nx * half[0] + ny * half[1] + nz * half[2], 0, 1) ** power * strength
        color += spec[..., None] * np.array(tint, np.float32)
    return color.astype(np.float32), alpha.astype(np.float32), h.astype(np.float32)


def _rays(rng, X: np.ndarray, Y: np.ndarray) -> np.ndarray:
    """Hazy shafts of blue light from the top left."""
    lx, ly = 260.0, -320.0
    angle = np.arctan2(Y - ly, X - lx)
    bands = _blur(rng.random(240).astype(np.float32)[None, :], 2.0)[0]
    lo, hi = -0.2, np.pi / 2 + 0.2
    value = np.interp((angle - lo) / (hi - lo) * 239, np.arange(240), bands)
    dist = np.hypot(X - lx, Y - ly)
    return (np.clip(value - 0.35, 0, 1) * 1.6) ** 2 * np.exp(-dist / 1300) * 0.5


def _depth_blur(img: np.ndarray) -> np.ndarray:
    """Shallow focus: sharp along FOCUS_Y, softer away from it (more so close to us)."""
    y = np.arange(BH, dtype=np.float32)
    above = np.clip((FOCUS_Y - FOCUS_BAND - y) / 620, 0, None) ** 1.2 * 22
    below = np.clip((y - FOCUS_Y - FOCUS_BAND) / 520, 0, None) ** 1.1 * 30
    amount = above + below
    levels = [0.0, 1.5, 3.5, 7.0, 12.0, 19.0, 28.0, 38.0]
    weights = np.zeros((len(levels), BH), np.float32)
    for i in range(len(levels) - 1):
        lo, hi = levels[i], levels[i + 1]
        part = (amount >= lo) & (amount < hi)
        t = (amount - lo) / (hi - lo)
        weights[i] += np.where(part, 1 - t, 0)
        weights[i + 1] += np.where(part, t, 0)
    out = np.zeros_like(img)
    for sigma, w in zip(levels, weights, strict=True):
        if w.max() > 0:
            out += (img if sigma == 0 else _blur(img, sigma)) * w[:, None, None]
    return out


def _bokeh_and_motes(rng) -> np.ndarray:
    """Out-of-focus discs and floating Shimmer motes, to add on top."""
    layer = np.zeros((BH, BW, 3), np.float32)
    palette = [_c(SHIMMER), _c(HOT), _c(HEX), _c((226, 180, 255))]

    def free(x, y, margin=60):
        return not (
            SX0 - margin < x < SX0 + SAFE_W + margin and SY0 - margin < y < SY0 + SAFE_H + margin
        )

    discs = 0
    while discs < 34:
        x, y, r = rng.uniform(0, BW), rng.uniform(0, BH), rng.uniform(16, 78)
        if not free(x, y, 40 + r):
            continue
        x0, x1 = max(0, int(x - r - 4)), min(BW, int(x + r + 5))
        y0, y1 = max(0, int(y - r - 4)), min(BH, int(y + r + 5))
        d = np.hypot(np.arange(x0, x1)[None, :] - x, np.arange(y0, y1)[:, None] - y)
        disc = np.clip((r - d) / 2.5, 0, 1) * (0.55 + 0.45 * np.clip(d / r, 0, 1) ** 3)
        color = palette[rng.choice(4, p=[0.45, 0.3, 0.15, 0.1])] * rng.uniform(0.06, 0.2)
        layer[y0:y1, x0:x1] += disc[..., None] * color
        discs += 1
    layer = _blur(layer, 1.5)

    points = np.zeros((BH, BW, 3), np.float32)
    motes = 0
    while motes < 190:
        x, y = rng.uniform(0, BW), rng.uniform(0, BH)
        if not free(x, y, 10):
            continue
        color = palette[rng.choice(4, p=[0.45, 0.25, 0.1, 0.2])]
        points[int(y), int(x)] += color * rng.uniform(1.5, 7.0)
        motes += 1
    return layer + _blur(points, 1.0) * 0.9 + _blur(points, 4.0) * 0.6


def _tone(img: np.ndarray, knee: float = 0.78) -> np.ndarray:
    """Soft roll-off of the highlights: bright colours glow into white instead of clipping."""
    over = np.maximum(img - knee, 0)
    return np.where(img > knee, knee + (1 - knee) * (1 - np.exp(-over / (1 - knee))), img)


def _finish(img: np.ndarray, rng) -> Image.Image:
    X, Y = np.meshgrid(
        np.linspace(-1, 1, BW, dtype=np.float32), np.linspace(-1, 1, BH, dtype=np.float32)
    )
    img = img * np.clip(1.1 - 0.42 * (X**2 * 0.8 + Y**2 * 1.0), 0.4, 1)[..., None]
    img = img * np.where(np.arange(BH) % 3 == 0, 0.93, 1.0).astype(np.float32)[:, None, None]
    img = img + rng.normal(0, 0.022, (BH, BW, 1)).astype(np.float32)
    out = Image.fromarray(np.clip(img * 255, 0, 255).astype(np.uint8))
    # Slight chromatic aberration towards the edges.
    channels = []
    for channel, scale in zip(out.split(), (1.003, 1.0015, 1.0), strict=True):
        if scale != 1.0:
            w, h = round(BW * scale), round(BH * scale)
            big = channel.resize((w, h), Image.Resampling.BICUBIC)
            channel = big.crop(
                ((w - BW) // 2, (h - BH) // 2, (w - BW) // 2 + BW, (h - BH) // 2 + BH)
            )
        channels.append(channel)
    return Image.merge("RGB", channels)


# -- the lettering ---------------------------------------------------------------------


def _brackets(color, box: tuple[int, int, int, int], arm: int = 46) -> Image.Image:
    layer = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    c = (*color, 170)
    x0, y0, x1, y1 = box
    for (x, y), (dx, dy) in (
        ((x0, y0), (1, 1)),
        ((x1, y0), (-1, 1)),
        ((x0, y1), (1, -1)),
        ((x1, y1), (-1, -1)),
    ):
        d.line([(x, y + dy * arm), (x, y), (x + dx * arm, y)], fill=c, width=2)
        d.rectangle((x + dx * 10 - 2, y + dy * 10 - 2, x + dx * 10 + 2, y + dy * 10 + 2), fill=c)
    return layer


def _lettering(img: Image.Image, fonts: Fonts, logo: Path | None) -> Image.Image:
    canvas = img.convert("RGBA")
    title_text = "SHIMMER ADDICT"
    logo_size, gap = 214, 64
    room = SAFE_W - 140 - (logo_size + gap if logo else 0)
    title_font = _fit(fonts.title, 150, title_text, room)
    kicker_font = _font(str(fonts.mono), 30)
    kicker_text = "LEAGUE OF LEGENDS  //  STREAM HIGHLIGHTS"

    # Glyph boxes, to stack the lines by what's visible.
    kt, kb = kicker_font.getbbox(kicker_text)[1::2]
    tt, tb = title_font.getbbox(title_text)[1::2]
    title_w = _width(title_text, title_font)
    lines = [("kicker", -kt), ("title", kb - kt + 26 - tt)]
    line_y = kb - kt + 26 + (tb - tt) + 30
    bottom = line_y + 5
    block_w = max(title_w, _width(kicker_text, kicker_font, 6))
    group_w = (logo_size + gap if logo else 0) + block_w
    left = (BW - group_w) / 2
    top = SY0 + (SAFE_H - bottom) / 2 + 4
    text_x = left + (logo_size + gap if logo else 0)

    _put(canvas, _brackets(HEX, (SX0 + 18, SY0 + 18, SX0 + SAFE_W - 18, SY0 + SAFE_H - 18)), (0, 0))
    if logo:
        mark = _round_icon(logo, logo_size, HOT, pad=16, ring_width=4)
        _put(canvas, mark, (left - 16, SY0 + (SAFE_H - logo_size) / 2 - 16))
    layer, pad = _text(kicker_text, kicker_font, HOT, spacing=6)
    _put(canvas, layer, (text_x - pad, top + lines[0][1] - pad))
    layer, pad = _text(title_text, title_font, WHITE, glow=SHIMMER, radius=22, strength=1.5)
    _put(canvas, layer, (text_x - pad, top + lines[1][1] - pad))
    _put(canvas, _neon_line(int(title_w), 5, HOT), (text_x - 18, top + line_y - 18))

    # HUD marks in the corners of the part every device shows.
    small = _font(str(fonts.mono), 21)
    layer, pad = _text("LIVE FROM THE STREAMS", small, LIME, spacing=3)
    rx = SX0 + SAFE_W - 46 - (layer.width - 2 * pad)
    _put(canvas, layer, (rx - pad, SY0 + 42 - pad))
    dot = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse((12, 12, 24, 24), fill=(*HOT, 255))
    halo = Image.new("RGBA", (36, 36), (*HOT, 0))
    halo.putalpha(dot.getchannel("A").filter(ImageFilter.GaussianBlur(4)))
    _put(canvas, Image.alpha_composite(halo, dot), (rx - 32, SY0 + 42 - 7))
    layer, pad = _text("ZAUN // UNDERCITY", small, MUTED, spacing=4)
    _put(canvas, layer, (SX0 + 46 - pad, SY0 + SAFE_H - 66 - pad))
    layer, pad = _text("MORE SHIMMER, EVERY GAME", small, MUTED, spacing=4)
    _put(
        canvas, layer, (SX0 + SAFE_W - 46 - (layer.width - 2 * pad) - pad, SY0 + SAFE_H - 66 - pad)
    )
    return canvas.convert("RGB")


def make_banner(fonts: Fonts, logo: Path | None, out: Path, seed: int = 3) -> None:
    """Write the banner to `out` (JPEG: YouTube takes up to 6 MB)."""
    rng = np.random.default_rng(seed)
    X, Y = np.meshgrid(np.arange(BW, dtype=np.float32), np.arange(BH, dtype=np.float32))

    scene = _floor(rng, X, Y)
    color, alpha, thickness = _shimmer(_drops(rng))
    glow = alpha * (0.35 + 0.65 * thickness)
    # Light the drops throw on the floor around and below them, then the drops, then their glow.
    pool = _blur(np.roll(glow, 16, axis=0), 70, 18)
    scene += pool[..., None] * (_c(HOT) * 0.35 + _c(SHIMMER) * 0.5) * 1.1
    scene = scene * (1 - alpha[..., None]) + color * alpha[..., None]
    halo = _blur(glow, 8) * 0.35 + _blur(glow, 30) * 0.28 + _blur(glow, 90) * 0.2
    scene += (halo * (1 - 0.8 * alpha))[..., None] * (_c(SHIMMER) * 0.8 + _c(HOT) * 0.2)

    # Haze, thicker in the distance, and shafts of blue light through it.
    s = _floor_scale(Y)
    haze = np.asarray(
        Image.fromarray(_fbm(rng, (BH // 4, BW // 4), (5, 9))).resize(
            (BW, BH), Image.Resampling.BICUBIC
        ),
        np.float32,
    )
    fog = np.clip((1 - s) ** 1.6 * 1.25, 0, 1) * (0.45 + 0.55 * haze)
    fog_color = _c(INDIGO) * 1.4 * (1 - haze[..., None]) + _c(SHIMMER) * 0.55 * haze[..., None]
    scene = scene * (1 - 0.5 * fog[..., None]) + fog_color * (0.5 * fog)[..., None]
    scene += (_rays(rng, X, Y) * (0.4 + 0.6 * haze))[..., None] * _c(HEX) * 0.55

    scene = _depth_blur(scene) + _bokeh_and_motes(rng)
    # Quieter behind the name.
    calm = np.exp(-(((X - BW / 2) / 860) ** 2) - ((Y - BH / 2) / 270) ** 2) * 0.5
    scene *= (1 - calm)[..., None]

    picture = _finish(_tone(scene), rng)
    banner = _lettering(picture, fonts, logo)
    out.parent.mkdir(parents=True, exist_ok=True)
    banner.save(out, quality=93, subsampling=0, optimize=True)

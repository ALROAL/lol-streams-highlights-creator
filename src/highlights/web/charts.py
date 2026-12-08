"""Chart geometry for the templates: small SVG charts drawn on the server.

The marks follow one spec: columns at most 24 wide with a 4-unit rounded top and a
square base, 2-unit gaps between them; lines 2 wide with a faint area wash; hairline
gridlines. One series per chart, in --series-1 (validated against the panel's surface).
static/app.js adds the hover layer: a tooltip per column, a crosshair on lines.
"""

import json
import math
from dataclasses import dataclass, field
from datetime import date


def nice_step(top: float, ticks: int = 4) -> float:
    """A round step (1, 2 or 5 times a power of ten) giving about `ticks` gridlines."""
    if top <= 0:
        return 1.0
    raw = top / ticks
    power = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 5, 10):
        if raw <= m * power:
            return m * power
    return 10 * power


def compact(n: float) -> str:
    """Axis numbers: in full under 10,000, then 12K / 1.5M."""
    if abs(n) >= 1e6:
        return f"{n / 1e6:.1f}".rstrip("0").rstrip(".") + "M"
    if abs(n) >= 1e4:
        return f"{n / 1e3:.0f}K"
    return f"{n:,.0f}"


def clock(seconds: float) -> str:
    s = max(0, round(seconds))
    return f"{s // 60}:{s % 60:02d}"


@dataclass
class Tick:
    pos: float  # y for value ticks, x for axis labels
    label: str


@dataclass
class Column:
    path: str
    x: float  # left edge of the hit area
    w: float
    value: str
    label: str


@dataclass
class ColumnChart:
    width: int
    height: int
    left: float
    right: float
    base: float
    columns: list[Column]
    y_ticks: list[Tick]
    x_ticks: list[Tick]
    peak: Tick | None = None  # the highest column's value, written above it
    peak_x: float = 0.0


def _column_path(x: float, w: float, top: float, base: float, r: float = 4.0) -> str:
    """A column with a rounded top and a square base."""
    h = base - top
    if h <= 0:
        return ""
    r = min(r, h, w / 2)
    return (
        f"M{x:.1f},{base:.1f}V{top + r:.1f}Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f}"
        f"H{x + w - r:.1f}Q{x + w:.1f},{top:.1f} {x + w:.1f},{top + r:.1f}V{base:.1f}Z"
    )


def daily_columns(
    days: list[tuple[date, int]], *, width: int = 1180, height: int = 230, unit: str = "views"
) -> ColumnChart | None:
    """A column per day."""
    if not days:
        return None
    left, right, top_pad, base = 46.0, width - 8.0, 22.0, height - 26.0
    top_value = max(v for _, v in days)
    step = nice_step(max(top_value, 1))
    y_max = step * max(1, math.ceil(top_value / step))
    scale = (base - top_pad) / y_max
    band = (right - left) / len(days)
    w = min(24.0, band - 2.0)
    columns: list[Column] = []
    peak = None
    peak_x = 0.0
    for i, (day, value) in enumerate(days):
        x = left + i * band + (band - w) / 2
        top = base - value * scale
        label = day.strftime("%b %d").upper()
        columns.append(
            Column(
                _column_path(x, w, top, base),
                left + i * band,
                band,
                f"{value:,} {unit}",
                f"{day:%a} {label}",
            )
        )
        if value == top_value and value > 0:
            peak, peak_x = Tick(top - 6, f"{value:,}"), x + w / 2
    y_ticks = [
        Tick(base - k * step * scale, compact(k * step)) for k in range(round(y_max / step) + 1)
    ]
    every = max(1, math.ceil(len(days) / 7))
    x_ticks = [
        Tick(left + i * band + band / 2, d.strftime("%b %d").upper())
        for i, (d, _) in enumerate(days)
        if (len(days) - 1 - i) % every == 0
    ]
    return ColumnChart(width, height, left, right, base, columns, y_ticks, x_ticks, peak, peak_x)


@dataclass
class LineChart:
    width: int
    height: int
    left: float
    right: float
    top: float
    base: float
    line: str
    area: str
    points: str  # JSON for the crosshair: [{"x":, "y":, "v":, "l":}]
    y_ticks: list[Tick]
    x_ticks: list[Tick]
    markers: list[Tick] = field(default_factory=list)  # chapters: x, name
    end: Tick | None = None  # the last value, written at the line's end
    end_x: float = 0.0


def retention_line(
    points: list[list[float]],
    duration_s: float,
    chapters: list[tuple[float, str]],
    *,
    width: int = 760,
    height: int = 230,
) -> LineChart | None:
    """Share of viewers still watching along the video, with the chapters marked."""
    if not points or not duration_s:
        return None
    left, right, top, base = 46.0, width - 52.0, 14.0, height - 30.0
    y_max = max(1.0, math.ceil(max(p[1] for p in points) * 4) / 4)
    sx = right - left
    sy = (base - top) / y_max

    def chapter_at(t: float) -> str:
        name = ""
        for at, label in chapters:
            if at <= t:
                name = label
        return name

    coords = []
    for ratio, watch, _relative in points:
        x = left + ratio * sx
        y = base - watch * sy
        t = ratio * duration_s
        coords.append(
            {
                "x": round(x, 1),
                "y": round(y, 1),
                "v": f"{watch * 100:.0f}% watching",
                "l": f"{clock(t)}" + (f" · {chapter_at(t)}" if chapters else ""),
            }
        )
    line = "M" + " L".join(f"{c['x']},{c['y']}" for c in coords)
    area = f"{line} L{coords[-1]['x']},{base} L{coords[0]['x']},{base} Z"
    y_ticks = [Tick(base - k * 0.25 * sy, f"{k * 25}%") for k in range(int(y_max * 4) + 1)]
    step = nice_step(duration_s, 6)
    step = max(30.0, round(step / 30) * 30)  # whole half-minutes
    x_ticks = [
        Tick(left + (k * step / duration_s) * sx, clock(k * step))
        for k in range(int(duration_s // step) + 1)
    ]
    markers = [
        Tick(left + min(1.0, at / duration_s) * sx, label) for at, label in chapters if at > 0
    ]
    last = points[-1][1]
    return LineChart(
        width,
        height,
        left,
        right,
        top,
        base,
        line,
        area,
        json.dumps(coords, separators=(",", ":")),
        y_ticks,
        x_ticks,
        markers,
        Tick(coords[-1]["y"], f"{last * 100:.0f}%"),
        coords[-1]["x"],
    )

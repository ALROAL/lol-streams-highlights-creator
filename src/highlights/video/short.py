"""YouTube Shorts: 1080x1920, the streamer's webcam on top and the game below, with the
streamer's words as captions, one phrase at a time with the word being said lit up.

    +-----------+   0
    |  webcam   |      the webcam's box, cropped around the face
    |  [NAME]   |
    +===========+ 640  neon line
    |  [SCORE]  |      the game's score panel (kills, K/D/A, CS, clock), blown up, and
    |  CAPTION  |      the captions, on a band just tall enough (a blurred copy of the game)
    +-----------+
    |   game    |      70% of the screen's width, so the whole fight is in it, following
    |           |      the streamer's champion (found by its health bar, the only green
    +-----------+      one), never showing the webcam again; thin neon line
    |    HUD    |      the game's own, abilities and all, as it is at the bottom of
    +-----------+      the screen (a strip as tall as its shape needs); thin neon line
    | (o) BRAND |      the channel's picture and name, on a band like the one above,
    +-----------+ 1920 with the rest of the height

Captions come from faster-whisper (run on this computer), with a time for each word.
"""

import functools
import logging
import math
import re
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from highlights.i18n import channel_name, tr
from highlights.video.cards import (
    GLASS,
    HOT,
    MUTED,
    SHIMMER,
    VOID,
    WHITE,
    Fonts,
    _font,
    _put,
    _round_icon,
    _text,
)
from highlights.video.clock import read_clock
from highlights.video.facecam import Box
from highlights.video.frames import FrameError, grab_frame

log = logging.getLogger(__name__)

W, H = 1080, 1920
TOP_H = 640  # the webcam's part
GAME_H = H - TOP_H
SRC_W, SRC_H = 1920, 1080
VIEW_W = 1344  # the game is shown this many of the screen's pixels wide (70%; less beside
# a wide webcam), all the rows there are room for...
MIN_GAME_H = 600  # ...and at least this many of them
HUD_PAD = 8  # pixels of the screen shown around the HUD
HUD_MAX_ZOOM = 1.8  # a small HUD is not blown up more than this (more of the screen instead)
TRACK_FPS = 4  # the champion is looked for this many times a second
TRACK_W = 960  # in frames this wide
BAR_W = 52  # a full health bar, in those frames...
MIN_BAR = 3  # ...and the least of one that is seen (the champion almost dead)
MISS = 1.0  # cost of a look without the champion's bar...
JUMP = 300  # ...and pixels (in those frames, across and down) it moving costs the same
STILL = 12  # bars within this many pixels are in the same place...
STILL_SHARE = 0.5  # ...and a bar in the same place in this share of the looks never moves
CENTRE = 0.06  # one this share of the width off the screen's middle is the champion's
HUD_AT = 0.9  # bars this far down the screen are the HUD's (a champion's is hidden there)
SMOOTH = 5  # looks the champion's place is the median of (a bar mistaken for one look)
OWN_BAR = {  # the streamer's own champion's health bar (HSV, OpenCV's scale)
    "green": ((45, 90, 120), (70, 255, 255)),
    "yellow": ((18, 120, 150), (34, 255, 255)),  # in colour-blind mode
}
MIN_SEEN = 0.1  # share of the looks the champion's bar must be found in
DEADZONE = 0.15  # the champion may wander this share of the view's width off its middle
EASE_S = 0.4  # ...before the view follows, taking about this long to catch up
EDGE = 0.15  # the champion fits in a view if it stays this share of its width off the sides
FITS = 0.9  # ...this share of the time
CAPTION_Y = TOP_H + 64
CAPTION_H = 80  # a caption's height (capitals, with their outline and shadow)
BAND_PAD = 18  # room kept over and under the score panel and captions, in the band
# The game's score panel and HUD go at the game's end (the victory or defeat banner, the stats
# after it): the panel's clock is read this often, from this long before the end on record
# (they can go a few seconds before it), and again this often around the last reading.
UI_LOOK_S = 1.0
UI_EARLY_S = 30.0
UI_FINE_S = 0.25
UI_WORKERS = 4
BRAND_MIN = 104  # the band with the channel's name at the bottom is at least this tall
LOGO = 72  # the channel's picture in it
SCORE_OUT_W = 672  # the game's score panel is shown this wide at most...
SCORE_MAX_ZOOM = 1.92  # ...and blown up no more than this
SCORE_ROUND = 0.3  # its corners' radius, as a share of its height
SUPER = 4  # rounded shapes are drawn this many times bigger, then shrunk (smooth edges)
CAPTION_GAP = 22  # captions sit this far under it
FACE_AT = 0.42  # the face's middle sits this far down the webcam's part
# Captions: Whisper's large-v3 turbo (much better than small over the game's noise), told
# the words it will hear (the champions, the streamer, the game's terms), and given a few
# seconds before the Short to start from (its words aren't shown).
WHISPER_MODEL = "large-v3-turbo"
LEAD_S = 4.0
GAME_TERMS = (
    "League of Legends, gank, flash, ult, ignite, TP, Baron, Drake, Herald, Atakhan, "
    "Voidgrubs, jungle, mid, bot, top, support, ADC, solo kill, outplay, dive, nexus, "
    "inhib, turret, CS, ward, GG"
)
# The champions' voice lines (see voicelines.py) this many words long or more, or a clause
# of one this long, said about as written (difflib's ratio, word by word: one word in five
# may be misheard), aren't the streamer's words. Shorter ones are everyday talk too ("just
# wait a little").
VOICE_MIN_WORDS = 4
VOICE_CLAUSE_WORDS = 5
VOICE_MATCH = 0.8
VOICE_LETTERS = 0.88  # ...and letter by letter this alike: a misheard word, not another one
VOICE_LONG = 7  # a line this long may also be heard with a word missing
# The game's announcer: its lines aren't the streamer's words.
ANNOUNCER = {
    "en": (
        "you have slain an enemy", "you have been slain", "an enemy has been slain",
        "an ally has been slain", "has been slain", "enemy double kill", "enemy triple kill",
        "enemy quadra kill", "enemy penta kill", "enemy pentakill", "double kill",
        "triple kill", "quadra kill", "quadrakill", "penta kill", "pentakill", "first blood",
        "shutdown", "enemy shutdown", "killing spree", "is on a rampage", "is on rampage",
        "is unstoppable", "is dominating", "is godlike", "is legendary", "has been shut down",
        "your team has destroyed a turret", "your turret has been destroyed",
        "your team has destroyed an inhibitor", "your inhibitor has been destroyed",
        "minions have spawned", "welcome to summoner's rift", "victory", "defeat",
    ),
    "es": (
        "has asesinado a un enemigo", "has sido asesinado", "un enemigo ha sido asesinado",
        "un aliado ha sido asesinado", "ha sido asesinado", "doble asesinato",
        "triple asesinato", "asesinato cuadruple", "cuadruple asesinato", "pentakill",
        "primera sangre", "racha de asesinatos", "tu equipo ha destruido una torreta",
        "tu torreta ha sido destruida", "los subditos han aparecido",
        "bienvenido a la grieta del invocador", "victoria", "derrota",
    ),
}  # fmt: skip
MAX_WORDS = 3  # per caption
MAX_CHARS = 16
PAUSE_S = 0.6  # a pause this long starts a new caption
HOLD_S = 0.4  # a caption stays this long after its last word (unless the next one starts)


class ShortError(Exception):
    pass


@dataclass(frozen=True)
class Word:
    start: float
    end: float
    text: str


def face_crop(cam: Box, face: Box) -> Box:
    """The part of the webcam shown: the shape of the top part, as big as the webcam
    allows, the face in the middle and a bit above."""
    aspect = W / TOP_H
    w = min(cam.w, round(cam.h * aspect))
    h = round(w / aspect)
    cx, cy = face.x + face.w / 2, face.y + face.h / 2
    x = min(max(cam.x, round(cx - w / 2)), cam.right - w)
    y = min(max(cam.y, round(cy - FACE_AT * h)), cam.bottom - h)
    return Box(x, y, w, h)


# -- following the champion ------------------------------------------------------------


def _level_box(hsv, x: int, y: int) -> bool:
    """Whether there's a champion's level just left of (x, y), where a health bar starts: a
    dark box with a white number in it."""
    box = hsv[max(0, y - 1) : y + 7, max(0, x - 13) : max(0, x - 5)]
    if box.size == 0:
        return False
    v, s = box[..., 2], box[..., 1]
    white = int(((v > 160) & (s < 90)).sum())
    return float((v < 90).mean()) >= 0.5 and 2 <= white <= 20


def _bars(frame) -> list[tuple[str, float, float]]:
    """Health bars in the streamer's own colour in a frame (BGR, TRACK_W wide): (colour,
    left end, row). Their own champion's bar is green (yellow in colour-blind mode); allies'
    are blue, enemies' red. A bar is solid (text in the colour, the chat's or the score's,
    has holes in it), no longer than a health bar (a spell being cast has one) and has the
    champion's level at its left (which tells even a nearly empty one from a speck)."""
    import cv2
    import numpy as np

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    found = []
    for colour, (low, high) in OWN_BAR.items():
        mask = cv2.inRange(hsv, low, high)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8))  # its ticks
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 5), np.uint8))  # specks
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        found += [
            (colour, float(x), float(y))
            for x, y, w, h, area in stats[1:]
            if 4 <= h <= 6 and MIN_BAR <= w <= BAR_W + 8 and area >= 0.9 * w * h
            and y < HUD_AT * frame.shape[0]  # the HUD's own big bar
            and _level_box(hsv, int(x), int(y))
        ]  # fmt: skip
    return found


def _spot(x: float, y: float) -> tuple[int, int]:
    return round(x / STILL), round(y / STILL)


def _unmoving(found: list[list[tuple[float, float]]]) -> set[tuple[int, int]]:
    """Places (rounded to STILL) where a bar is in most frames: the HUD's (the team's
    portraits), unless it's the middle of the screen, the champion's with the camera
    locked on it."""
    counts: dict[tuple[int, int], int] = {}
    for bars in found:
        for spot in {_spot(x, y) for x, y in bars}:
            counts[spot] = counts.get(spot, 0) + 1
    return {
        spot
        for spot, n in counts.items()
        if n >= STILL_SHARE * len(found)
        and abs(spot[0] * STILL + BAR_W / 2 - TRACK_W / 2) > CENTRE * TRACK_W
    }


def _best_path(found: list[list[tuple[float, float]]]) -> tuple[float, dict[int, float]]:
    """The champion's bar through the frames: one bar or none in each, a frame without one
    costing MISS and a move costing its length over JUMP. So a jump (the camera snapping
    back to the champion) is taken, but not a jump to something in its colour for a
    frame and back. Returns the cost and {frame: left end}."""
    n = len(found)
    cost: list[list[float]] = []
    back: list[list[tuple[int, int] | None]] = []
    for i, bars in enumerate(found):
        cost.append([])
        back.append([])
        for x, y in bars:
            best, via = MISS * i, None  # starting here
            for pi in range(i):
                for pj, (px, py) in enumerate(found[pi]):
                    c = cost[pi][pj] + MISS * (i - pi - 1) + (abs(x - px) + abs(y - py)) / JUMP
                    if c < best:
                        best, via = c, (pi, pj)
            cost[-1].append(best)
            back[-1].append(via)
    best, end = MISS * n, None  # no bar at all
    for i in range(n):
        for j in range(len(found[i])):
            if cost[i][j] + MISS * (n - 1 - i) < best:
                best, end = cost[i][j] + MISS * (n - 1 - i), (i, j)
    path = {}
    while end is not None:
        i, j = end
        path[i] = found[i][j][0]
        end = back[i][j]
    return best, path


def _champion_track(found: list[list[tuple[str, float, float]]]) -> dict[int, float]:
    """The champion's bar through the frames, in whichever colour it is. {frame: left
    end}"""
    best_cost, best = None, {}
    for colour in OWN_BAR:
        bars = [[(x, y) for c, x, y in f if c == colour] for f in found]
        hud = _unmoving(bars)
        bars = [[b for b in f if _spot(*b) not in hud] for f in bars]
        cost, path = _best_path(bars)
        if best_cost is None or cost < best_cost:
            best_cost, best = cost, path
    return best


def track_champion(video: Path, start: float, length: float) -> list[float] | None:
    """Where the streamer's champion is across the clip (x in the video's pixels), TRACK_FPS
    times a second, or None if its health bar isn't found often enough (the champion
    dead, a colour-blind setting it doesn't know). With the camera unlocked it's anywhere;
    between sightings it's where it was last seen."""
    import numpy as np

    th = round(TRACK_W * SRC_H / SRC_W)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{length:.3f}",
         "-vf", f"fps={TRACK_FPS},scale={TRACK_W}:{th}", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    frames = np.frombuffer(raw, np.uint8).reshape(-1, th, TRACK_W, 3)
    at = _champion_track([_bars(f) for f in frames])
    if len(frames) == 0 or len(at) < MIN_SEEN * len(frames):
        return None
    k = SRC_W / TRACK_W
    seen = sorted(at)
    xs = np.interp(range(len(frames)), seen, [at[i] for i in seen])  # holds at the ends
    padded = np.pad(xs, SMOOTH // 2, mode="edge")
    xs = np.median(np.lib.stride_tricks.sliding_window_view(padded, SMOOTH), axis=1)
    return [float((x + BAR_W / 2) * k) for x in xs]


def _pan(champion: list[float], w: int, lo: int, hi: int) -> list[int]:
    """The view's left edge at each point: it stays put while the champion is near its
    middle, then follows, easing in."""
    centre = min(max(champion[0], lo + w / 2), hi + w / 2)
    slack = DEADZONE * w
    ease = 1 - math.exp(-1 / (TRACK_FPS * EASE_S))
    want = centre
    out = []
    for x in champion:
        if x > want + slack:
            want = x - slack
        elif x < want - slack:
            want = x + slack
        want = min(max(want, lo + w / 2), hi + w / 2)
        centre += (want - centre) * ease
        out.append(round(centre - w / 2))
    return out


def _path(xs: list[int], lo: int, hi: int) -> str:
    """An ffmpeg expression for the view's left edge at time t, going straight from point
    to point (TRACK_FPS a second): ifs nested as a balanced tree, to keep it shallow."""
    step = 1 / TRACK_FPS
    if len(xs) < 2 or min(xs) == max(xs):
        return str(xs[0] if xs else lo)

    def part(i: int, j: int) -> str:
        if j - i == 1:
            a, b = xs[i], xs[i + 1]
            return str(a) if a == b else f"{a}+{b - a}*(t-{i * step:.3f})*{TRACK_FPS}"
        m = (i + j) // 2
        return f"if(lt(t,{m * step:.3f}),{part(i, m)},{part(m, j)})"

    return f"clip({part(0, len(xs) - 1)},{lo},{hi})"


@dataclass(frozen=True)
class GameView:
    """The part of the game shown: a box of this size, its left edge moving within
    [lo, hi] to follow the champion, shown `out_h` tall in the Short."""

    w: int
    h: int
    y: int
    lo: int
    hi: int
    out_h: int
    xs: list[int]  # its left edge, TRACK_FPS times a second

    @property
    def expr(self) -> str:
        return _path(self.xs, self.lo, self.hi)


def hud_strip(hud: Box | None, cam: Box) -> tuple[Box, int] | None:
    """The part of the screen shown in the strip at the bottom, the HUD with a little
    around it (more if it's small, on the side away from the webcam), and the strip's
    height."""
    if hud is None:
        return None
    y = max(0, hud.y - HUD_PAD)
    lo, hi = 0, SRC_W  # how far it may reach: to the webcam, if it's beside the HUD
    if cam.bottom > y:
        if cam.x >= hud.right:
            hi = cam.x
        elif cam.right <= hud.x:
            lo = cam.right
    x0, x1 = max(lo, hud.x - HUD_PAD), min(hi, hud.right + HUD_PAD)
    short = round(W / HUD_MAX_ZOOM) - (x1 - x0)
    if short > 0:
        grow_left = min(x0 - lo, max(short // 2, short - (hi - x1)))
        x0, x1 = x0 - grow_left, min(hi, x1 + short - grow_left)
    crop = Box(x0, y, x1 - x0, SRC_H - y)
    return crop, round(W * crop.h / crop.w / 2) * 2


def game_view(
    cam: Box,
    champion: list[float] | None,
    room: int = GAME_H,
    play_h: int = SRC_H,
    play_top: int = 0,
) -> GameView:
    """The part of the game shown: VIEW_W of the screen's pixels wide (all of a fight,
    not just the champion), from the screen's rows between `play_top` and `play_h` (under
    the score panel and above the HUD, which are shown on their own), never with the
    webcam in it, and following the champion (the middle of the screen if it wasn't
    found). Shown W wide, so no more than `room` tall: fewer rows (the middle ones) if
    there are too many.

    All those rows beside the webcam if the champion stays in them (well inside);
    otherwise the rows above (or below) the webcam, if there are enough of them; else all
    the rows beside the webcam anyway."""
    champion = champion or [SRC_W / 2]

    def view(y: int, rows: int, lo: int = 0, hi: int = SRC_W) -> GameView:
        w = min(VIEW_W, hi - lo) // 2 * 2
        h = min(rows, room * w // W) // 2 * 2
        out_h = round(W * h / w / 2) * 2
        return GameView(w, h, y + (rows - h) // 2, lo, hi - w, out_h, [])

    def fits(v: GameView) -> float:
        reach = [abs(x - min(max(x, v.lo + v.w / 2), v.hi + v.w / 2)) for x in champion]
        return sum(r <= (0.5 - EDGE) * v.w for r in reach) / len(champion)

    rows = play_h - play_top
    if cam.y >= play_h or cam.bottom <= play_top:  # the webcam isn't in these rows
        full = view(play_top, rows)
    elif cam.x + cam.w / 2 > SRC_W / 2:  # it is: beside it
        full = view(play_top, rows, hi=cam.x)
    else:
        full = view(play_top, rows, lo=cam.right)
    chosen = full
    if fits(full) < FITS:
        above, below = min(cam.y, play_h) - play_top, play_h - max(cam.bottom, play_top)
        if max(above, below) >= MIN_GAME_H:
            chosen = view(play_top, above) if above >= below else view(play_h - below, below)
    return GameView(
        chosen.w, chosen.h, chosen.y, chosen.lo, chosen.hi, chosen.out_h,
        _pan(champion, chosen.w, chosen.lo, chosen.hi),
    )  # fmt: skip


# -- captions --------------------------------------------------------------------------


@functools.cache
def whisper(models: Path, name: str = WHISPER_MODEL):
    from faster_whisper import WhisperModel

    return WhisperModel(name, device="cpu", compute_type="int8", download_root=str(models))


def _plain(text: str) -> str:
    """Lower case, without accents or punctuation, to compare words."""
    text = unicodedata.normalize("NFKD", text.lower())
    return re.sub(r"[^a-z0-9' ]", "", "".join(c for c in text if not unicodedata.combining(c)))


def without_announcer(words: list[Word], language: str | None) -> list[Word]:
    """The words without the game announcer's lines ("double kill", "has been slain")."""
    lines = sorted(
        (line.split() for line in ANNOUNCER.get(language or "", ())), key=len, reverse=True
    )
    plain = [_plain(w.text).replace(" ", "") for w in words]
    keep = [True] * len(words)
    i = 0
    while i < len(words):
        hit = next((len(ln) for ln in lines if plain[i : i + len(ln)] == ln), 0)
        for j in range(i, i + hit):
            keep[j] = False
        i += hit or 1
    return [w for w, k in zip(words, keep, strict=True) if k]


def _voice_patterns(lines: list[str]) -> list[list[str]]:
    """Each line's words, and each of its clauses' (the streamer may catch only one)."""
    found: dict[tuple[str, ...], None] = {}
    for line in lines:
        whole = _plain(line).split()
        if len(whole) >= VOICE_MIN_WORDS:
            found[tuple(whole)] = None
        for part in re.split(r"[.!?;,:\u2026\u2014\u2013]+", line):
            words = _plain(part).split()
            if len(words) >= VOICE_CLAUSE_WORDS:
                found[tuple(words)] = None
    return [list(p) for p in found]


def without_voice_lines(words: list[Word], lines: list[str]) -> list[Word]:
    """The words without the champions' voice lines in them."""
    if not words or not lines:
        return words
    plain = [_plain(w.text).replace(" ", "") for w in words]
    have = set(plain)
    keep = [True] * len(words)
    for line in _voice_patterns(lines):
        distinct = set(line)
        if len(distinct & have) < VOICE_MATCH * len(distinct):
            continue  # most of its words were never said
        n = len(line)
        for i in range(len(words)):
            for m in (n - 1, n, n + 1) if n >= VOICE_LONG else (n, n + 1):
                if i + m > len(words):
                    continue
                window = plain[i : i + m]
                if SequenceMatcher(None, window, line, autojunk=False).ratio() < VOICE_MATCH:
                    continue
                letters = SequenceMatcher(None, " ".join(window), " ".join(line), autojunk=False)
                if letters.ratio() >= VOICE_LETTERS:
                    keep[i : i + m] = [False] * m
    return [w for w, k in zip(words, keep, strict=True) if k]


def transcribe(
    video: Path,
    start: float,
    length: float,
    models: Path,
    language: str | None = None,
    vocabulary: list[str] | None = None,
    voice_lines: list[str] | None = None,
) -> list[Word]:
    """What the streamer says, word by word (times in seconds from `start`), in
    `language` (detected if None), with the `vocabulary` it's likely to use, without the
    announcer's and the champions' `voice_lines`."""
    import numpy as np

    lead = min(LEAD_S, start)  # heard, for the context, but not shown
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start - lead:.3f}", "-i", str(video),
         "-t", f"{length + lead:.3f}", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    segments, _ = whisper(models / "whisper").transcribe(
        audio,
        language=language,
        word_timestamps=True,
        vad_filter=True,
        condition_on_previous_text=False,
        hotwords=", ".join([*(vocabulary or []), GAME_TERMS]),
    )
    words = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text and w.end - lead > 0.05:
                words.append(Word(max(0.0, w.start - lead), w.end - lead, text))
    return without_voice_lines(without_announcer(words, language), voice_lines or [])


def phrases(words: list[Word]) -> list[list[Word]]:
    out: list[list[Word]] = []
    for w in words:
        cur = out[-1] if out else None
        if (
            cur is None
            or len(cur) >= MAX_WORDS
            or w.start - cur[-1].end > PAUSE_S
            or len(" ".join(x.text for x in [*cur, w])) > MAX_CHARS
            or re.search(r"[.!?]$", cur[-1].text)
        ):
            out.append([w])
        else:
            cur.append(w)
    return out


def cues(groups: list[list[Word]]) -> list[tuple[int, int, int, int]]:
    """When each word is lit: (start, end, phrase, word), in hundredths of a second (the
    subtitles' unit), one after another and never two at once: the renderer would put the
    second on another line, and leave it there while it lasts."""
    out = []
    last = 0
    for gi, group in enumerate(groups):
        nxt = groups[gi + 1][0].start if gi + 1 < len(groups) else math.inf
        for i, w in enumerate(group):
            end = group[i + 1].start if i + 1 < len(group) else min(nxt, w.end + HOLD_S)
            start_cs, end_cs = max(round(w.start * 100), last), round(end * 100)
            if end_cs > start_cs:  # a word said at the same time as the next is skipped
                out.append((start_cs, end_cs, gi, i))
                last = end_cs
    return out


def _ass_time(cs: int) -> str:
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_color(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"&H00{b:02X}{g:02X}{r:02X}"


def _clean(text: str) -> str:
    return text.upper().replace("{", "(").replace("}", ")").replace("\\", "/")


def score_place(score: Box | None, y: int = 0) -> Box | None:
    """Where the game's score panel goes in the Short: `y` down, in the middle, blown
    up."""
    if score is None:
        return None
    zoom = min(SCORE_MAX_ZOOM, SCORE_OUT_W / score.w)
    w, h = round(score.w * zoom / 2) * 2, round(score.h * zoom / 2) * 2
    return Box((W - w) // 2, y, w, h)


def band_needs(score: Box | None, captions: bool) -> int:
    """How tall the band over the game must be for the score panel and the captions."""
    placed = score_place(score)
    inside = (placed.h if placed else 0) + (CAPTION_H if captions else 0)
    if placed and captions:
        inside += CAPTION_GAP
    return inside + 2 * BAND_PAD


def captions_ass(words: list[Word], font_name: str, y: int = CAPTION_Y) -> str:
    """An ASS subtitle file: each phrase in white, the word being said in pink (only its
    colour changes, so nothing moves). Always one line, always in the same place."""
    hot, white = _ass_color(HOT), _ass_color(WHITE)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {W}",
        f"PlayResY: {H}",
        "WrapStyle: 2",  # never broken onto two lines (a phrase is short enough)
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Cap,{font_name},84,{white},{white},&H00100507,&H90100507,-1,0,0,0,100,100,2,0,"
        f"1,7,4,8,60,60,{y},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    groups = phrases(words)
    at = f"{{\\pos({W // 2},{y})}}"  # placed, so the renderer never moves it
    for start, end, gi, i in cues(groups):
        text = " ".join(
            f"{{\\c{hot}}}{_clean(x.text)}{{\\c{white}}}" if j == i else _clean(x.text)
            for j, x in enumerate(groups[gi])
        )
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,,0,0,0,,{at}{text}")
    return "\n".join(lines) + "\n"


# -- the frame around it ---------------------------------------------------------------


def _radius(box: Box) -> int:
    return round(box.h * SCORE_ROUND)


def rounded_mask(w: int, h: int) -> Image.Image:
    """White where a box of this size with the score panel's rounded corners is, smooth at
    the edges (drawn bigger, then shrunk)."""
    big = Image.new("L", (w * SUPER, h * SUPER), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        [0, 0, w * SUPER - 1, h * SUPER - 1], radius=_radius(Box(0, 0, w, h)) * SUPER, fill=255
    )
    return big.resize((w, h), Image.LANCZOS)


def brand(fonts: Fonts, logo: Path | None) -> Image.Image:
    """The channel's picture, name and tagline, side by side, as on the videos' title
    card."""
    dark = {"glow": VOID, "radius": 6, "strength": 1.4}  # readable on a bright blur
    name, pad = _text(channel_name().upper(), _font(str(fonts.bold), 40), WHITE, spacing=5, **dark)
    tagline = tr("THE BEST FROM LEAGUE OF LEGENDS STREAMS")
    line, line_pad = _text(tagline, _font(str(fonts.mono), 22), MUTED, spacing=2, **dark)
    icon = _round_icon(logo, LOGO, SHIMMER, ring_width=3) if logo else None
    ring = (icon.width - LOGO) // 2 if icon else 0
    text_x = LOGO + 26 if icon else 0
    w = text_x + max(name.width - 2 * pad, line.width - 2 * line_pad)
    img = Image.new("RGBA", (w + 2 * ring, LOGO + 2 * ring), (0, 0, 0, 0))
    if icon:
        _put(img, icon, (0, 0))
    _put(img, name, (ring + text_x - pad, ring + 4 - pad))
    _put(img, line, (ring + text_x + 2 - line_pad, ring + 48 - line_pad))
    return img


def overlay(
    streamer: str,
    fonts: Fonts,
    hud_at: int | None = None,
    score: Box | None = None,
    brand_at: int | None = None,
    logo: Path | None = None,
) -> Image.Image:
    """What goes over the video: the neon line between the webcam and the game (and
    thinner ones above the HUD's strip, which starts at `hud_at`, and the band with the
    channel's name, at `brand_at`), a frame around the game's score panel (at `score`,
    the panel itself goes under it), the streamer's name on the webcam and the channel's
    in its band."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    g.rectangle([0, TOP_H - 6, W, TOP_H + 6], fill=(*HOT, 200))
    lines = [at for at in (hud_at, brand_at) if at is not None and at < H]
    for at in lines:
        g.rectangle([0, at - 3, W, at + 3], fill=(*HOT, 140))
    if score is not None:  # a shadow, so it stands off the game
        g.rounded_rectangle(
            [score.x - 8, score.y - 4, score.right + 8, score.bottom + 12],
            radius=_radius(score) + 8,
            fill=GLASS,
        )
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(10)))
    d = ImageDraw.Draw(img)
    d.rectangle([0, TOP_H - 3, W, TOP_H + 2], fill=(*HOT, 255))
    d.rectangle([0, TOP_H - 1, W, TOP_H], fill=(255, 220, 245, 255))
    for at in lines:
        d.rectangle([0, at - 1, W, at], fill=(*HOT, 255))
    if score is not None:
        clear = Image.new("RGBA", (score.w, score.h), (0, 0, 0, 0))
        img.paste(clear, (score.x, score.y), rounded_mask(score.w, score.h))  # the panel
        fw, fh = score.w + 4, score.h + 4  # the frame, 2 pixels outside the panel
        frame = Image.new("RGBA", (fw * SUPER, fh * SUPER), (0, 0, 0, 0))
        ImageDraw.Draw(frame).rounded_rectangle(
            [0, 0, fw * SUPER - 1, fh * SUPER - 1],
            radius=(_radius(score) + 2) * SUPER,
            outline=(*HOT, 255),
            width=2 * SUPER,
        )
        img.alpha_composite(frame.resize((fw, fh), Image.LANCZOS), (score.x - 2, score.y - 2))

    font = _font(str(fonts.bold), 40)
    name = streamer.upper()
    tw = round(d.textlength(name, font=font))
    x0, y1 = 28, TOP_H - 28
    y0 = y1 - 64
    d.rectangle([x0, y0, x0 + tw + 48, y1], fill=GLASS)
    d.rectangle([x0, y0, x0 + 6, y1], fill=(*HOT, 255))
    d.text((x0 + 26, y0 + 10), name, font=font, fill=(*WHITE, 255))
    if brand_at is not None and brand_at < H:  # in the middle of its band
        mark = brand(fonts, logo)
        _put(img, mark, ((W - mark.width) // 2, brand_at + (H - brand_at - mark.height) // 2))
    return img


# -- rendering -------------------------------------------------------------------------


def ui_until(video: Path, start: float, length: float, end_at: float) -> float | None:
    """How long into the Short (from `start` in `video`, `length` long) the game's score
    panel and HUD are on screen, if they go before the Short ends: the game ends at about
    `end_at` in the file, and they go with the panel's clock, the last moment that can be
    read."""
    stop = start + length
    first = max(start, end_at - UI_EARLY_S)
    if first >= stop:
        return None

    def readable(t: float) -> bool:
        try:
            return read_clock(grab_frame(str(video), t)) is not None
        except FrameError:
            return False

    times = [first + i * UI_LOOK_S for i in range(int((stop - first) / UI_LOOK_S) + 1)]
    with ThreadPoolExecutor(UI_WORKERS) as pool:
        seen = list(pool.map(readable, times))
    if True not in seen or seen[-1]:
        return None  # never seen here (another layout) or there to the end
    last = len(seen) - 1 - seen[::-1].index(True)
    if len(seen) - 1 - last < 2:
        return None  # only the very last look missed it: a misread
    gone = times[last + 1]
    steps = int(UI_LOOK_S / UI_FINE_S)
    fine = [times[last] + i * UI_FINE_S for i in range(1, steps)]
    with ThreadPoolExecutor(UI_WORKERS) as pool:
        looks = zip(fine, pool.map(readable, fine), strict=True)
        gone = next((t for t, ok in looks if not ok), gone)
    return gone - start


def render_short(
    video: Path,
    start: float,
    length: float,
    cam: Box,
    face: Box,
    streamer: str,
    fonts: Fonts,
    models: Path,
    out: Path,
    work: Path,
    hud: Box | None = None,
    score: Box | None = None,
    preset: str = "fast",
    crf: int = 20,
    logo: Path | None = None,
    ui_for: float | None = None,
    language: str | None = None,
    vocabulary: list[str] | None = None,
    voice_lines: list[str] | None = None,
) -> list[Word]:
    """Encode the Short. `hud` and `score` are the game's HUD and score panel on the
    screen, if they were found, `logo` the channel's picture, `ui_for` how long they are
    shown (all along if None: see ui_until). Returns the words used for the captions."""
    words = transcribe(video, start, length, models, language, vocabulary, voice_lines)
    top = face_crop(cam, face)
    strip = hud_strip(hud, cam)
    # Under the webcam: the band with the score panel and captions, just tall enough, the
    # game, the HUD and the band with the channel's name, with the rest of the height.
    room = GAME_H - (strip[1] if strip else 0)  # for all but the HUD
    play_h = strip[0].y if strip else SRC_H
    # Under the score panel, and the line its height under it (some streamers' frames per
    # second and ping), so neither is in the game's part as well.
    play_top = score.bottom + score.h if score else 0
    band = band_needs(score, bool(words))
    game = game_view(
        cam, track_champion(video, start, length), room - band - BRAND_MIN, play_h, play_top
    )
    low = room - band - game.out_h  # the band with the channel's name
    y = TOP_H + BAND_PAD
    score_at = score_place(score, y)
    ass = work / "captions.ass"
    cap_y = score_at.bottom + CAPTION_GAP if score_at else y
    ass.write_text(captions_ass(words, "Chakra Petch", cap_y), encoding="utf-8")

    png = work / "overlay.png"
    hud_at = TOP_H + band + game.out_h if strip else None
    overlay(streamer, fonts, hud_at, score_at, H - low, logo).save(png)
    fade = 0.25
    parts = {  # each part of the Short: the screen's crop (x as an expression) and height
        "top": (top.w, top.h, str(top.x), top.y, TOP_H),
        "game": (game.w, game.h, f"'{game.expr}'", game.y, game.out_h),
    }
    if strip:
        s, s_h = strip
        parts["hud"] = (s.w, s.h, str(s.x), s.y, s_h)
    sources = [*parts, "score"] if score_at else list(parts)
    # The HUD, until it goes from the screen, if it does: then a band like the others.
    hud_goes = strip is not None and ui_for is not None
    hud = "hud_end" if hud_goes else "hud"
    stack = ["top", "band", "shown", *([hud] if strip else []), "low"]

    def blur(h: int) -> str:  # (boxblur's radius can't pass a quarter of the height)
        return f"boxblur={max(1, min(24, h // 4 - 1))}:2,eq=brightness=-0.18:saturation=0.7"

    top_rows, low_rows = min(band, game.out_h), min(low, game.out_h)
    graph = (
        # The boxes are in 1080p pixels: a broadcast in another size is made 1080p first.
        f"[0:v]scale={SRC_W}:{SRC_H},split={len(sources)}"
        f"{''.join(f'[src_{p}]' for p in sources)};"
        + "".join(
            f"[src_{p}]crop={w}:{h}:{x}:{y},scale={W}:{out_h}:flags=lanczos,setsar=1[{p}];"
            for p, (w, h, x, y, out_h) in parts.items()
        )
        # The bands: the top (and the bottom) of the game shown, mirrored (so they carry
        # on from the game's edge), stretched, blurred and darkened.
        + f"[game]split={4 if hud_goes else 3}[shown][mirror_top][mirror_low]"
        f"{'[mirror_hud]' if hud_goes else ''};"
        f"[mirror_top]crop={W}:{top_rows}:0:0,vflip,scale={W}:{band},{blur(band)}[band];"
        f"[mirror_low]crop={W}:{low_rows}:0:{game.out_h - low_rows},vflip,"
        f"scale={W}:{low},{blur(low)}[low];"
    )
    if strip and hud_goes:
        s_h = strip[1]
        hud_rows = min(s_h, game.out_h)
        graph += (
            f"[mirror_hud]crop={W}:{hud_rows}:0:{game.out_h - hud_rows},vflip,"
            f"scale={W}:{s_h},{blur(s_h)}[hud_bare];"
            f"[hud][hud_bare]overlay=0:0:enable='gte(t,{ui_for:.3f})'[hud_end];"
        )
    graph += "".join(f"[{p}]" for p in stack) + f"vstack={len(stack)}[stack];"
    inputs = ["-i", str(video), "-i", str(png)]
    # The panel (and its frame, in the overlay) until it goes from the screen, if it does.
    shown = f":enable='lt(t,{ui_for:.3f})'" if score_at and ui_for is not None else ""
    if score and score_at:  # with its corners rounded off by a mask (input 2)
        mask = work / "score_mask.png"
        rounded_mask(score_at.w, score_at.h).save(mask)
        inputs += ["-i", str(mask)]
        graph += (
            f"[src_score]crop={score.w}:{score.h}:{score.x}:{score.y},"
            f"scale={score_at.w}:{score_at.h}:flags=lanczos,setsar=1,format=rgba[score_rgb];"
            f"[2:v]format=gray[score_alpha];[score_rgb][score_alpha]alphamerge[score];"
            f"[stack][score]overlay={score_at.x}:{score_at.y}{shown}[stack2];"
        )
    under = "stack2" if score_at else "stack"
    if shown:  # then the overlay without the panel's frame (input 3)
        bare = work / "overlay_bare.png"
        overlay(streamer, fonts, hud_at, None, H - low, logo).save(bare)
        inputs += ["-i", str(bare)]
        graph += (
            f"[{under}][1:v]overlay=0:0{shown}[with_score];"
            f"[with_score][3:v]overlay=0:0:enable='gte(t,{ui_for:.3f})'[framed];"
        )
    else:
        graph += f"[{under}][1:v]overlay=0:0[framed];"
    graph += (
        f"[framed]ass={ass.as_posix()}:fontsdir={fonts.bold.parent.as_posix()},"
        f"format=yuv420p[v];"
        f"[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:d={fade},"
        f"afade=t=out:st={length - fade:.3f}:d={fade}[a]"
    )
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
        *inputs, "-filter_complex", graph,
        "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", str(out),
    ]  # fmt: skip
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ShortError(result.stderr.strip()[-500:] or "ffmpeg failed")
    return words

"""Find the streamer's webcam in a broadcast, for the top of a Short.

Every streamer puts their camera somewhere else (tyler1 and Nemesis bottom right, next to
the minimap; Doublelift bottom left), and layouts change, so it's found in each game:

1. A face detector (OpenCV's YuNet) runs on frames taken across the game. The webcam's
   face is the one found in the same place in most of them.
2. Edges (Canny) found in most of the frames are still ones: overlays, the HUD, the
   webcam's border and edges in the streamer's room; the game's edges move. The webcam's
   top and bottom borders are the longest still lines above and below the face, and
   where they end are its left and right edges. A border that isn't there (a webcam in a
   corner) is the screen's edge.

3. No face in enough frames (a cap over the eyes, like Rekkles's): a webcam in a corner
   of the screen is still found without one, as the rectangle there whose top (or bottom)
   border and inner side are still lines, wider than tall (the minimap is square), where
   part of the picture moves (the streamer) and most doesn't (the room). Its face is
   taken to be where it moves.

Nothing found (the camera is off): no webcam, and no Short.

The same still edges show the game's HUD at the bottom of the screen (abilities and all)
and its score panel at the top right (kills, K/D/A, CS, clock), which a Short shows too.
"""

import hashlib
import logging
import statistics
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from highlights.video.frames import FrameError, grab_frame

log = logging.getLogger(__name__)

MODEL = "face_detection_yunet_2023mar.onnx"  # OpenCV's model zoo, fetched on first use
MODEL_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/" + MODEL
MODEL_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
WORK_W, WORK_H = 960, 540  # frames are searched at half of 1080p
SAMPLES = 24
MIN_SHARE = 0.4  # the face must be found in this share of the frames
NEAR = 0.6  # faces this close (in face widths) are the same one
MIN_GAP = 0.35  # the webcam reaches at least this many face sizes past the face...
MAX_REACH = 6.0  # ...and at most this many
CANNY_LOW, CANNY_HIGH = 40, 120
STILL_SHARE = 0.5  # an edge in at least this share of the frames is a still one
GAP = 4  # pixels a thickened line may skip (where something covers it)
EXACT_GAP = 12  # ...and a line on its exact row, which zigzags off it
MIN_FILL = 0.5  # share of its length a line on its exact row must be drawn over
SIDE_FILL = 0.9  # a still vertical line over this share of the webcam's height is a side
# A webcam without a frame of its own (Werlyb's) has borders only where the picture meets the
# game, broken where their colours match. When the borders found make a box too big for a
# webcam, they're looked for again jumping gaps this wide, on lines drawn over this share.
WIDE_GAP = 24
WIDE_FILL = 0.8
MAX_W, MAX_H = 0.5, 0.6  # a webcam is at most this share of the screen's width and height
# A webcam in a corner, found without a face: its size as a share of the screen's...
CORNER_W = (0.15, 0.45)
CORNER_H = (0.15, 0.5)
CORNER_ASPECT = (1.1, 2.4)  # ...its width over its height (the minimap's is about 1)
MOVE_STD = 20  # a pixel whose brightness varies this much across the frames moves...
CORNER_MOVING = (0.05, 0.6)  # ...and the share of the webcam's pixels that do (the streamer)
HUD_ROWS = 0.1  # the HUD is looked for in this share of the screen's bottom rows...
HUD_DENSE = 0.1  # ...in the columns with still edges in this share of them
HUD_GAP = 16  # gaps (pixels) between the HUD's parts
HUD_MIN_W = 0.2  # it's at least this share of the screen's width
HUD_SEARCH = 0.25  # its top line is in this share of the screen's bottom rows...
HUD_TOP = 0.15  # ...the first row with still edges across this share of its width
HUD_ABOVE = 12  # pixels above it the HUD reaches (the portrait's ring, the champion's name)
SCORE_W = 0.3  # the score panel is looked for in this share of the screen's width (right)...
SCORE_ROWS = 0.1  # ...and of its height (top)
SCORE_DENSE = 0.05  # rows and columns with still edges in this share of it are the panel's
SCORE_GAP = 30  # gaps (pixels) between its parts
SCORE_MIN_W = 0.1  # it's at least this share of the screen's width
SCORE_PAD = 5  # pixels around its icons


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int

    def scaled(self, k: float) -> "Box":
        return Box(round(self.x * k), round(self.y * k), round(self.w * k), round(self.h * k))

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h


@dataclass(frozen=True)
class Facecam:
    box: Box  # the webcam, in the video's pixels
    face: Box  # the face found in it, in the video's pixels
    share: float  # share of the frames the face was found in
    hud: Box | None = None  # the game's HUD at the bottom (abilities), in the video's pixels
    score: Box | None = None  # its score panel at the top right (kills, K/D/A, CS, clock)


def model_file(models: Path) -> Path:
    """The face detector's model, downloaded (and checked) the first time."""
    path = models / MODEL
    if path.exists():
        return path
    log.info("Downloading the face detector's model")
    data = httpx.get(MODEL_URL, follow_redirects=True, timeout=60).raise_for_status().content
    if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise OSError(f"{MODEL} from {MODEL_URL} isn't the expected file")
    models.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_bytes(data)
    part.replace(path)
    return path


def _detector(models: Path):
    import cv2

    return cv2.FaceDetectorYN.create(
        str(model_file(models)), "", (WORK_W, WORK_H), score_threshold=0.75
    )


def _faces(detector, frame: np.ndarray) -> list[Box]:
    import cv2

    bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
    _, found = detector.detect(bgr)
    if found is None:
        return []
    return [Box(int(f[0]), int(f[1]), int(f[2]), int(f[3])) for f in found if f[2] >= 18]


def _steady_face(per_frame: list[list[Box]]) -> tuple[Box, float] | None:
    """The face found in about the same place in most frames, with the share."""
    all_faces = [f for faces in per_frame for f in faces]
    best: tuple[Box, float] | None = None
    for f in all_faces:
        cx, cy = f.x + f.w / 2, f.y + f.h / 2
        near = []
        for faces in per_frame:
            hits = [
                g
                for g in faces
                if abs(g.x + g.w / 2 - cx) < NEAR * f.w and abs(g.y + g.h / 2 - cy) < NEAR * f.h
            ]
            if hits:
                near.append(hits[0])
        share = len(near) / len(per_frame)
        if best is None or share > best[1]:
            box = Box(
                round(statistics.median(g.x for g in near)),
                round(statistics.median(g.y for g in near)),
                round(statistics.median(g.w for g in near)),
                round(statistics.median(g.h for g in near)),
            )
            best = (box, share)
    return best if best and best[1] >= MIN_SHARE else None


def still_edges(frames: list[np.ndarray]) -> np.ndarray:
    """Where the frames have an edge (Canny) in most of them: overlays, the HUD, the
    webcam's border, and edges in the streamer's room. The game's edges move."""
    import cv2

    edges = np.stack(
        [cv2.Canny(cv2.cvtColor(f, cv2.COLOR_RGB2GRAY), CANNY_LOW, CANNY_HIGH) > 0 for f in frames]
    )
    return edges.mean(axis=0) >= STILL_SHARE


def _thick(edges: np.ndarray) -> np.ndarray:
    """A line can wobble by a pixel between frames (or zigzag, when the stream scaled the
    camera): thicken it so it holds together."""
    import cv2

    return cv2.dilate(edges.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0


def _run(line: np.ndarray, at: int, gap: int) -> tuple[int, int] | None:
    """The stretch of `line` (booleans) through position `at`, jumping gaps of `gap`."""
    if not line[max(0, at - gap) : at + gap + 1].any():
        return None
    lo = hi = at
    skipped = 0
    while lo > 0 and skipped <= gap:
        lo -= 1
        skipped = 0 if line[lo] else skipped + 1
    lo += skipped
    skipped = 0
    while hi < len(line) - 1 and skipped <= gap:
        hi += 1
        skipped = 0 if line[hi] else skipped + 1
    hi -= skipped
    return lo, hi


def _longest(edges: np.ndarray, face: Box, rows, gap: int, fill: float = 0.0):
    """The longest line of `edges` among `rows` that crosses the face's columns (with half
    a face to spare) and is drawn over `fill` of its length: (row, left end, right end)."""
    cx = face.x + face.w // 2
    best = None
    for y in rows:
        run = _run(edges[y], cx, gap)
        if run is None or run[0] > face.x - face.w // 2 or run[1] < face.right + face.w // 2:
            continue
        if edges[y, run[0] : run[1] + 1].mean() < fill:
            continue
        if best is None or run[1] - run[0] > best[2] - best[1] + gap:
            best = (y, *run)
    return best


def _border(
    raw: np.ndarray, face: Box, rows, gap: int = GAP, fill: float = 0.0
) -> tuple[int, int, int] | None:
    """The webcam's top (or bottom) border among `rows`, read two ways.

    With every line thickened by a pixel, a border that zigzags between two rows (a camera
    the stream scaled) holds together, and it is the longest line. But it can run on into
    an overlay's border a pixel off it (tyler1's webcam into the minimap's). On its exact
    row it doesn't, but there it needs bigger gaps jumped, which can carry it on into a
    pattern next to it (Nemesis's minimap frame). Each overshoots where the other doesn't:
    the border ends where the first of the two ends. (row, left end, right end)"""
    thick = _longest(_thick(raw), face, rows, gap, fill)
    if thick is None:
        return None
    y = thick[0]
    exact = _longest(raw, face, range(y - 1, y + 2), EXACT_GAP, MIN_FILL)
    if exact is None:
        return thick
    return y, max(thick[1], exact[1]), min(thick[2], exact[2])


def _find_box(face: Box, raw: np.ndarray, wide: bool = False) -> Box:
    """The webcam around the face: its top and bottom borders are the longest still lines
    above and below the face, and where they end are its left and right edges (an edge in
    the streamer's room doesn't stop them). A border that isn't there is the screen's edge.
    A box too big for a webcam: the borders are looked for again with wide gaps (see
    WIDE_GAP), and that box is kept if it's a webcam's size."""
    h, w = raw.shape
    size = max(face.w, face.h)
    gap, reach = round(MIN_GAP * size), round(MAX_REACH * size)
    jump, fill = (WIDE_GAP, WIDE_FILL) if wide else (GAP, 0.0)
    top = _border(raw, face, range(face.y - gap, max(-1, face.y - reach), -1), jump, fill)
    bottom = _border(raw, face, range(face.bottom + gap, min(h, face.bottom + reach)), jump, fill)
    ends = [b for b in (top, bottom) if b is not None]
    if not ends:
        box = Box(0, 0, w, h)
        return box if wide else _wider(face, raw, box)
    # Both found: the inner ends (a border may run on into an overlay next to it).
    left = max(b[1] for b in ends)
    right = min(b[2] for b in ends)
    y0 = top[0] + 1 if top else 0
    y1 = bottom[0] if bottom else h
    box = _sides(raw, face, Box(left, y0, right - left + 1, y1 - y0))
    return box if wide else _wider(face, raw, box)


def _fits(box: Box, raw: np.ndarray) -> bool:
    h, w = raw.shape
    return box.w <= MAX_W * w and box.h <= MAX_H * h


def _wider(face: Box, raw: np.ndarray, box: Box) -> Box:
    """`box`, or if it's too big for a webcam, the one found jumping wide gaps (if that
    one isn't)."""
    if _fits(box, raw):
        return box
    wide = _find_box(face, raw, wide=True)
    return wide if _fits(wide, raw) else box


def _sides(raw: np.ndarray, face: Box, box: Box) -> Box:
    """A border can also run on into an overlay's on the same row (Jankos's webcam's top
    into the minimap's frame and the scoreboard's): then the webcam's side is the first
    still vertical line past the face that runs its whole height. The streamer's room has
    vertical edges too, but they're broken up (by the streamer, by things in front)."""
    if box.h < 8:
        return box
    fill = _thick(raw)[box.y + 2 : box.bottom - 2].mean(axis=0)
    gap = round(MIN_GAP * max(face.w, face.h))
    left, right = box.x, box.right - 1
    right = next((x for x in range(face.right + gap, right) if fill[x] >= SIDE_FILL), right)
    left = next((x for x in range(face.x - gap, left, -1) if fill[x] >= SIDE_FILL), left)
    return Box(left, box.y, right - left + 1, box.h)


def _corner_cam(raw: np.ndarray, frames: list[np.ndarray]) -> tuple[Box, Box] | None:
    """A webcam in a corner of the screen, found without a face, and where the streamer is
    in it (see the module's docstring): (webcam, a face-sized box where it moves)."""
    h, w = raw.shape
    thick = _thick(raw)
    gray = np.stack([f.mean(axis=2) for f in frames])
    moving = gray.std(axis=0) >= MOVE_STD
    lo_w, hi_w = round(CORNER_W[0] * w), round(CORNER_W[1] * w)
    lo_h, hi_h = round(CORNER_H[0] * h), round(CORNER_H[1] * h)
    found: list[tuple[int, Box]] = []
    for bottom in (True, False):
        # The border's row, from the farthest from the corner (the biggest webcam) in.
        rows = range(h - hi_h, h - lo_h + 1) if bottom else range(hi_h, lo_h - 1, -1)
        for left in (True, False):
            for y in rows:
                run = _run(thick[y], 0 if left else w - 1, GAP)
                if run is None:
                    continue
                y0, y1 = (y + 1, h) if bottom else (0, y)
                fill = thick[y0 + 2 : y1 - 2].mean(axis=0)
                reach = run[1] + 1 if left else w - run[0]
                # The inner side: a still vertical line the border reaches, with none
                # inside (a webcam next to the minimap makes one rectangle with it).
                sides = [x for x in range(w) if fill[x] >= SIDE_FILL]
                box = None
                for cw in range(min(reach, hi_w), lo_w - 1, -1):
                    edge = cw - 1 if left else w - cw
                    if fill[edge] < SIDE_FILL:
                        continue
                    x0, x1 = (0, cw - 1) if left else (w - cw, w - 1)
                    if any(x0 + 3 < x < x1 - 3 for x in sides):
                        continue
                    box = Box(x0, y0, cw, y1 - y0)
                    break
                if box is None or not CORNER_ASPECT[0] <= box.w / box.h <= CORNER_ASPECT[1]:
                    continue
                inside = moving[box.y : box.bottom, box.x : box.right]
                if not CORNER_MOVING[0] <= inside.mean() <= CORNER_MOVING[1]:
                    continue
                found.append((box.w * box.h, box))
                break  # the farthest row that makes a webcam is its border
    if not found:
        return None
    box = max(found, key=lambda f: f[0])[1]
    ys, xs = np.nonzero(moving[box.y : box.bottom, box.x : box.right])
    size = round(0.2 * box.w)
    cx, cy = box.x + int(np.median(xs)), box.y + int(np.percentile(ys, 25))
    return box, Box(cx - size // 2, cy - size // 2, size, size)


def find_hud(raw: np.ndarray, cam: Box) -> Box | None:
    """The game's HUD at the bottom of the screen (the champion's stats, portrait,
    abilities and items): the still edges in the bottom rows around the middle, apart from
    the webcam (and the minimap past it, or past a gap). It reaches up to its top line,
    and a bit above that."""
    h, w = raw.shape
    y0 = round(h * (1 - HUD_ROWS))
    cols = raw[y0:].mean(axis=0) >= HUD_DENSE
    if cam.bottom > y0:
        cols[max(0, cam.x) : cam.right] = False
    run = _run(cols, w // 2, HUD_GAP)
    if run is None or run[1] - run[0] < HUD_MIN_W * w:
        return None
    lo, hi = run
    rows = raw[:, lo : hi + 1].mean(axis=1)
    lines = [y for y in range(round(h * (1 - HUD_SEARCH)), h) if rows[y] >= HUD_TOP]
    if not lines:
        return None
    top = max(0, lines[0] - HUD_ABOVE)
    return Box(lo, top, hi - lo + 1, h - top)


def find_score(raw: np.ndarray) -> Box | None:
    """The game's score panel at the top right of the screen (the teams' kills, the
    player's K/D/A and CS, the clock): the first band of still edges at the top of the
    screen's right side (its icons; the numbers change), out to the screen's edge. Not the
    line under it some streamers have (frames per second and ping)."""
    h, w = raw.shape
    x0 = round(w * (1 - SCORE_W))
    area = raw[: round(h * SCORE_ROWS), x0:]
    rows = np.flatnonzero(area.mean(axis=1) >= SCORE_DENSE)
    if len(rows) == 0:
        return None
    top = bottom = int(rows[0])
    for y in rows[1:]:
        if y > bottom + 2:
            break
        bottom = int(y)
    cols = area[top : bottom + 1].mean(axis=0) >= SCORE_DENSE
    xs = np.flatnonzero(cols)
    run = _run(cols, int(xs[-1]), SCORE_GAP) if len(xs) else None
    if run is None or w - (x0 + run[0]) < SCORE_MIN_W * w:
        return None
    left = max(0, x0 + run[0] - SCORE_PAD)
    y0, y1 = max(0, top - SCORE_PAD), min(h, bottom + SCORE_PAD + 1)
    return Box(left, y0, w - left, y1 - y0)


def find_facecam(
    video: Path, start_s: float, end_s: float, models: Path, samples: int = SAMPLES
) -> Facecam | None:
    """The webcam in [start_s, end_s] of a video, or None if there's no face on it."""
    frames: list[Image.Image] = []
    step = (end_s - start_s) / samples
    for i in range(samples):
        try:
            frames.append(grab_frame(str(video), start_s + (i + 0.5) * step))
        except FrameError as exc:
            log.warning("%s: %s", video.name, exc)
    return facecam_in(frames, models, samples=samples)


def facecam_in(
    images: list[Image.Image], models: Path, samples: int = SAMPLES, screen_w: int = 1920
) -> Facecam | None:
    """The webcam on frames taken across a game (at any size), in the pixels of a screen
    `screen_w` wide, or None if there's no face on it (or too few frames, of `samples`)."""
    if len(images) < samples // 2:
        return None
    frames = [
        np.asarray(img.convert("RGB").resize((WORK_W, WORK_H), Image.BILINEAR)) for img in images
    ]
    scale = screen_w / WORK_W
    detector = _detector(models)
    found = _steady_face([_faces(detector, f) for f in frames])
    raw = still_edges(frames)
    if found is not None:
        face, share = found
        box = _find_box(face, raw)
    else:
        corner = _corner_cam(raw, frames)
        if corner is None:
            return None
        box, face = corner
        share = 0.0
    hud, score = find_hud(raw, box), find_score(raw)
    return Facecam(
        box.scaled(scale),
        face.scaled(scale),
        share,
        hud and hud.scaled(scale),
        score and score.scaled(scale),
    )

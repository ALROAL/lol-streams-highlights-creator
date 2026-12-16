"""Join pieces of videos into one, with short crossfades, in a single ffmpeg run.

Each piece is read with its own input (-ss before -i only decodes from the keyframe
before it), brought to 1920x1080 at 60 fps with 48 kHz stereo sound (silence for pieces
without sound, or the sound of another file, like the game's under a card), and chained
with xfade / acrossfade.
"""

import contextlib
import json
import math
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

WIDTH, HEIGHT, FPS = 1920, 1080, 60
# No sound at all: a broadcast Twitch muted without saying so, or that lost its sound (a
# quiet room, or a quiet moment in the game, is still well above this).
SILENCE_DB = -80
SILENCE_MIN_S = 1.5


class RenderError(Exception):
    pass


@dataclass(frozen=True)
class Piece:
    path: Path
    duration: float
    start: float | None = None  # None: from the beginning of the file
    has_audio: bool = True
    # Sound from another file (e.g. the game's, under a card), from this position.
    audio_from: Path | None = None
    audio_start: float = 0.0
    volume: float = 1.0
    # (from, seconds): the sound fades out there, and is silent after.
    fade_out: tuple[float, float] | None = None


def probe(path: Path) -> tuple[float, bool]:
    """A file's duration and whether it has sound."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RenderError(f"Can't read {path.name}: {result.stderr.strip()[-200:]}")
    info = json.loads(result.stdout)
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    return float(info["format"]["duration"]), has_audio


def silences(path: Path, start: float, end: float) -> list[tuple[float, float]]:
    """The stretches of [start, end] in the file with no sound at all."""
    result = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "info",
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{end - start:.3f}",
            "-i",
            str(path),
            "-vn",
            "-af",
            f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN_S}",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RenderError(f"Can't read {path.name}: {result.stderr.strip()[-200:]}")
    found, began = [], None
    for kind, t in re.findall(r"silence_(start|end): (-?[\d.]+)", result.stderr):
        if kind == "start":
            began = start + max(0.0, float(t))
        elif began is not None:
            found.append((began, min(end, start + float(t))))
            began = None
    if began is not None:
        found.append((began, end))
    return found


def sounding(start: float, end: float, silent: list[tuple[float, float]]) -> tuple[float, float]:
    """The longest stretch of [start, end] outside the silent ones."""
    pieces, at = [], start
    for a, b in sorted(silent):
        pieces.append((at, max(at, a)))
        at = max(at, b)
    pieces.append((at, max(at, end)))
    return max(pieces, key=lambda p: p[1] - p[0])


def usable_length(duration: float) -> float:
    """A piece's length in whole frames, minus one frame of margin, so a crossfade never
    starts after the piece has ended."""
    return math.floor(duration * FPS) / FPS - 1 / FPS


def timeline(pieces: list[Piece], transition: float) -> tuple[list[float], float]:
    """Where each piece starts in the result (its crossfade in begins there), and the
    result's length."""
    starts, length = [], 0.0
    for i, p in enumerate(pieces):
        start = length - transition if i else 0.0
        starts.append(start)
        length = start + usable_length(p.duration)
    return starts, length


def build_command(
    pieces: list[Piece], out: Path, transition: float, preset: str, crf: int
) -> tuple[list[str], float]:
    """The ffmpeg command, and the length of the result."""
    if not pieces:
        raise RenderError("Nothing to render")
    args = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
    filters = []
    n_inputs = 0
    for i, p in enumerate(pieces):
        if p.start is not None:
            args += ["-ss", f"{p.start:.3f}"]
        args += ["-t", f"{p.duration:.3f}", "-i", str(p.path)]
        video_in = n_inputs
        n_inputs += 1
        if p.audio_from is not None:
            args += [
                "-ss",
                f"{p.audio_start:.3f}",
                "-t",
                f"{p.duration:.3f}",
                "-i",
                str(p.audio_from),
            ]
            audio_in = f"{n_inputs}:a:0"
            n_inputs += 1
        elif p.has_audio:
            audio_in = f"{video_in}:a:0"
        else:
            args += ["-f", "lavfi", "-t", f"{p.duration:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            audio_in = f"{n_inputs}:a:0"
            n_inputs += 1
        # Sound and picture are cut to the same whole number of frames, or they would drift
        # apart a little more with every crossfade.
        usable = usable_length(p.duration)
        filters.append(
            f"[{video_in}:v:0]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={WIDTH}:{HEIGHT}:-1:-1,setsar=1,setpts=PTS-STARTPTS,fps={FPS},"
            f"trim=end_frame={round(usable * FPS)},format=yuv420p[v{i}]"
        )
        shape = ""
        if p.volume != 1.0:
            shape += f",volume={p.volume:.3f}"
        if p.fade_out:
            at, length = p.fade_out
            shape += f",afade=t=out:st={at:.3f}:d={length:.3f}"
        filters.append(
            f"[{audio_in}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"asetpts=PTS-STARTPTS,apad,atrim=end={usable:.6f}{shape}[a{i}]"
        )

    video, audio = "v0", "a0"
    starts, length = timeline(pieces, transition)
    for i in range(1, len(pieces)):
        filters.append(
            f"[{video}][v{i}]xfade=transition=fade:duration={transition}:"
            f"offset={starts[i]:.3f}[vx{i}]"
        )
        filters.append(f"[{audio}][a{i}]acrossfade=d={transition}[ax{i}]")
        video, audio = f"vx{i}", f"ax{i}"
    # xfade may hand on frames as 4:4:4, which the "high" profile can't encode.
    filters.append(f"[{video}]format=yuv420p[vout]")
    video = "vout"

    args += [
        "-filter_complex",
        ";".join(filters),
        "-map",
        f"[{video}]",
        "-map",
        f"[{audio}]",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-profile:v",
        "high",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        "-f",
        "mp4",
        str(out),
    ]
    return args, length


def render(
    pieces: list[Piece],
    out: Path,
    transition: float = 0.5,
    preset: str = "fast",
    crf: int = 20,
    on_progress: Callable[[float, float], None] | None = None,
) -> None:
    """Render to `out` (written next to it first, then renamed).
    on_progress(seconds done, total seconds) follows the encoding."""
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(f".{out.name}.part")
    args, length = build_command(pieces, part, transition, preset, crf)
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors, text=True)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                key, _, value = line.strip().partition("=")
                if key == "out_time_us" and value.isdigit() and on_progress:
                    on_progress(min(int(value) / 1e6, length), length)
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            with contextlib.suppress(FileNotFoundError):
                part.unlink()
            raise
        if code != 0:
            errors.seek(0)
            # The cause comes first; what follows is mostly other threads giving up.
            message = " | ".join(errors.read().decode(errors="replace").strip().splitlines()[:3])
            with contextlib.suppress(FileNotFoundError):
                part.unlink()
            raise RenderError(f"ffmpeg failed: {message}")
    part.replace(out)

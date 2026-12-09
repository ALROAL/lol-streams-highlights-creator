"""When the streamer is talking, so a clip doesn't cut them off mid-reaction.

Loudness can't tell: the game is never quiet. A voice detector (Silero's, which comes with
faster-whisper) hears speech over the game's sound. Champions' and the announcer's lines
are speech too, but they're short; a clip only goes on while speech carries on past its
end, and only so far.
"""

import subprocess
from pathlib import Path

RATE = 16000
JOIN_S = 0.3  # speech this close after the edge still counts as going on
VAD = {
    "threshold": 0.5,
    "min_speech_duration_ms": 250,
    "min_silence_duration_ms": 600,  # a shorter gap is a breath, not a pause
    "speech_pad_ms": 150,
}


def speech(path: Path, lo: float, hi: float) -> list[tuple[float, float]]:
    """The stretches of speech between positions lo and hi of a file (seconds)."""
    import numpy as np
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    lo = max(0.0, lo)
    if hi <= lo:
        return []
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{lo:.3f}", "-i", str(path),
         "-t", f"{hi - lo:.3f}", "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        capture_output=True,
    ).stdout  # fmt: skip
    if not raw:
        return []
    audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    found = get_speech_timestamps(audio, VadOptions(**VAD))
    return [(lo + c["start"] / RATE, lo + c["end"] / RATE) for c in found]


def follow_speech(
    path: Path,
    start: float,
    end: float,
    back_s: float,
    ahead_s: float,
    duration: float | None = None,
) -> tuple[float, float]:
    """A clip's edges moved so it doesn't start or stop while the streamer is talking: its
    start back to where they began (at most `back_s`), its end on until they pause (at most
    `ahead_s`, and the file's `duration`)."""
    first = max(0.0, start - back_s)
    last = end + ahead_s if duration is None else min(duration, end + ahead_s)
    spans = speech(path, first, last)
    for a, b in spans:
        if a < start < b:
            start = max(first, a)
            break
    for a, b in spans:
        if a <= end + JOIN_S and b > end:
            end = min(last, b)
    return start, end

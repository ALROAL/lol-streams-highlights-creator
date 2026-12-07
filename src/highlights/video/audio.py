"""How loud a video's soundtrack is over time, to cut clips at quiet moments."""

import math
import subprocess
from pathlib import Path

import numpy as np

RATE = 8000  # plenty to tell loud from quiet
WINDOW_S = 0.1


class Loudness:
    def __init__(self, rms: np.ndarray, window_s: float = WINDOW_S) -> None:
        self.rms = rms
        self.window_s = window_s

    @classmethod
    def of(cls, path: Path) -> "Loudness | None":
        """RMS loudness per 0.1 s of a file's audio. None if it has no audio."""
        args = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-vn", "-ac", "1"]
        args += ["-ar", str(RATE), "-f", "s16le", "-"]
        result = subprocess.run(args, capture_output=True)
        samples = np.frombuffer(result.stdout, dtype=np.int16)
        if result.returncode != 0 or samples.size == 0:
            return None
        per_window = int(RATE * WINDOW_S)
        usable = samples[: samples.size // per_window * per_window].astype(np.float32) / 32768
        return cls(np.sqrt(np.mean(usable.reshape(-1, per_window) ** 2, axis=1)))

    def quietest(self, lo: float, hi: float) -> float:
        """The middle of the quietest 0.1 s between positions lo and hi (seconds)."""
        first = max(0, math.ceil(lo / self.window_s))
        last = min(len(self.rms), math.floor(hi / self.window_s))
        if last <= first:
            return (lo + hi) / 2
        i = first + int(np.argmin(self.rms[first:last]))
        return (i + 0.5) * self.window_s

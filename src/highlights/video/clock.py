"""Read League's in-game clock (top-right corner, e.g. "04:56") from a video frame."""

import re
import subprocess

import numpy as np
from PIL import Image, ImageOps

# Where the clock sits, as fractions of the frame. At 1920x1080 the digits are at about
# x 1855-1910, y 6-24; the box is wider to allow for small layout differences.
CLOCK_BOX = (0.935, 0.0, 1.0, 0.035)  # left, top, right, bottom
CLOCK_RE = re.compile(r"(\d{1,2})[:.](\d{2})")


def crop_clock(
    frame: Image.Image, box: tuple[float, float, float, float] = CLOCK_BOX
) -> Image.Image:
    w, h = frame.size
    left, top, right, bottom = box
    return frame.crop((int(left * w), int(top * h), int(right * w), int(bottom * h)))


def prepare(crop: Image.Image, scale: int = 4) -> Image.Image:
    """Grayscale, enlarge and turn the light-on-dark digits into black-on-white for OCR."""
    gray = ImageOps.grayscale(crop)
    gray = gray.resize((gray.width * scale, gray.height * scale), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray)
    threshold = max(110, int(np.percentile(pixels, 85)) - 25)
    return Image.fromarray(np.where(pixels > threshold, 0, 255).astype(np.uint8))


def ocr(image: Image.Image) -> str:
    """Run tesseract on a single text line, allowing only digits and separators."""
    result = subprocess.run(
        [
            "tesseract",
            "stdin",
            "stdout",
            "--psm",
            "7",
            "-c",
            "tessedit_char_whitelist=0123456789:/.",
        ],
        input=_png_bytes(image),
        capture_output=True,
        check=True,
    )
    return result.stdout.decode("utf-8", "replace").strip()


def parse_clock(text: str) -> int | None:
    """'04:56' -> 296. Takes the last mm:ss in the text (the clock is right-most)."""
    matches = CLOCK_RE.findall(text)
    if not matches:
        return None
    minutes, seconds = (int(x) for x in matches[-1])
    if seconds >= 60 or minutes > 90:
        return None
    return minutes * 60 + seconds


def read_clock(frame: Image.Image) -> int | None:
    """Seconds shown on the in-game clock, or None if there is no readable clock."""
    return parse_clock(ocr(prepare(crop_clock(frame))))


def _png_bytes(image: Image.Image) -> bytes:
    import io

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()

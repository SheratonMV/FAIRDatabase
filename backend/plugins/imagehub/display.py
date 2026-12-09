"""How an image is shown in a browser: the preview in the bucket and the thumbnails
in the export's dashboard.

8-bit images (L, RGB) are shown as they are. 16-bit greyscale images (common in
microscopy) cannot be shown as they are and are often dim, so they get a contrast
stretch: per image, the 0.5th to 99.5th percentile of the pixel values goes to black
to white, and values outside are clipped. The export's dashboard and README state
the stretch; the original file is never changed. Other pixel formats (32-bit, float,
16-bit colour) are not shown.

This runs inside the web process, so a large image must not cost much memory. No
float copy and no full-size 16-bit copy of the pixels is made: the image is read in
strips of rows, once for a histogram of the 65,536 possible values (which gives the
percentiles) and once through a lookup table from value to grey level. Besides the
image Pillow already holds (2 bytes per pixel), only the 8-bit result (1 byte per
pixel) and small fixed-size arrays are kept.
"""
import numpy as np
from PIL import Image

LOW, HIGH = 0.5, 99.5
_SIXTEEN_BIT = ("I;16", "I;16L", "I;16B", "I;16N")
_VALUES = 1 << 16
# About this many pixels per strip: bounds the temporary arrays to a few MB.
_STEP = 1 << 18


def _strips(image):
    """``(first row, 1-D uint16 array)`` per strip of rows."""
    width, height = image.size
    rows = max(1, _STEP // width)
    for top in range(0, height, rows):
        yield top, np.asarray(image.crop((0, top, width, min(top + rows, height)))).reshape(-1)


def _percentiles(counts, percents):
    """``np.percentile(pixels, percents)`` (its default, linear interpolation), from the
    pixels' histogram instead of a sorted copy. Same index and interpolation arithmetic
    as numpy, so the values are the same."""
    cumulative = np.cumsum(counts)
    n = int(cumulative[-1])
    virtual = (n - 1) * (np.asarray(percents, dtype=np.float64) / 100)
    below = np.floor(virtual)
    above = np.minimum(below + 1, n - 1)
    # The k-th smallest pixel (from 0) is the first value with more than k pixels
    # at or below it.
    a = np.searchsorted(cumulative, below, side="right").astype(np.float64)
    b = np.searchsorted(cumulative, above, side="right").astype(np.float64)
    t = virtual - below
    diff = b - a
    return np.where(t >= 0.5, b - diff * (1 - t), a + diff * t)


def for_display(image):
    """``(PIL image in L or RGB, contrast)``, or ``(None, None)`` for a pixel format
    that is not shown. ``contrast`` is None for an image shown as it is, else a
    sentence for the page: what was stretched, and from which values."""
    if image.mode in ("L", "RGB"):
        return image, None
    if image.mode not in _SIXTEEN_BIT:
        return None, None
    counts = np.zeros(_VALUES, dtype=np.int64)
    for _, strip in _strips(image):
        counts += np.bincount(strip, minlength=_VALUES)
    low, high = _percentiles(counts, [LOW, HIGH])
    if high > low:
        values = np.arange(_VALUES, dtype=np.float64)
        lut = np.round(np.clip((values - low) / (high - low), 0, 1) * 255).astype(np.uint8)
    else:
        lut = np.zeros(_VALUES, dtype=np.uint8)  # a flat image: nothing to stretch
    width, height = image.size
    shown = np.empty(width * height, dtype=np.uint8)
    for top, strip in _strips(image):
        np.take(lut, strip, out=shown[top * width:top * width + strip.size])
    shown = Image.fromarray(shown.reshape(height, width))  # 2-D uint8: mode L
    contrast = (f"16-bit image, shown with a contrast stretch: the {LOW:g}th to {HIGH:g}th "
                f"percentile of its pixel values ({low:,.0f} to {high:,.0f}) as black to "
                "white. The original file is unchanged.")
    return shown, contrast


# For the export's README and dashboard, when some thumbnails were stretched.
THUMBNAIL_NOTE = (f"Thumbnails of 16-bit images are shown with a contrast stretch per image: "
                  f"the {LOW:g}th to {HIGH:g}th percentile of its pixel values as black to "
                  "white. The image files themselves are the originals, unchanged.")

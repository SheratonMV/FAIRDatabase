"""How an image is shown in a browser: the preview in the bucket and the thumbnails
in the export's dashboard.

8-bit images (L, RGB) are shown as they are. 16-bit greyscale images (common in
microscopy) cannot be shown as they are and are often dim, so they get a contrast
stretch: per image, the 0.5th to 99.5th percentile of the pixel values goes to black
to white, and values outside are clipped. The export's dashboard and README state
the stretch; the original file is never changed. Other pixel formats (32-bit, float, 16-bit colour) are not shown.
"""
import numpy as np
from PIL import Image

LOW, HIGH = 0.5, 99.5
_SIXTEEN_BIT = ("I;16", "I;16L", "I;16B", "I;16N")


def for_display(image):
    """``(PIL image in L or RGB, contrast)``, or ``(None, None)`` for a pixel format
    that is not shown. ``contrast`` is None for an image shown as it is, else a
    sentence for the page: what was stretched, and from which values."""
    if image.mode in ("L", "RGB"):
        return image, None
    if image.mode not in _SIXTEEN_BIT:
        return None, None
    pixels = np.asarray(image, dtype=np.float64)
    low, high = np.percentile(pixels, [LOW, HIGH])
    if high > low:
        scaled = np.clip((pixels - low) / (high - low), 0, 1)
    else:
        scaled = np.zeros_like(pixels)  # a flat image: nothing to stretch
    shown = Image.fromarray(np.round(scaled * 255).astype(np.uint8))  # 2-D uint8: mode L
    contrast = (f"16-bit image, shown with a contrast stretch: the {LOW:g}th to {HIGH:g}th "
                f"percentile of its pixel values ({low:,.0f} to {high:,.0f}) as black to "
                "white. The original file is unchanged.")
    return shown, contrast

# For the export's README and dashboard, when some thumbnails were stretched.
THUMBNAIL_NOTE = (f"Thumbnails of 16-bit images are shown with a contrast stretch per image: "
                  f"the {LOW:g}th to {HIGH:g}th percentile of its pixel values as black to "
                  "white. The image files themselves are the originals, unchanged.")

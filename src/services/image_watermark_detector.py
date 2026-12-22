"""Conservative corner-mark verification on bright or textured backgrounds.

Only locates visible marks; pixel restoration remains in GeminiWatermarkTool.
The upstream V2 template and its license are in assets/gemini_watermark.
"""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# Each invocation is already bounded by the service's image-processing slots.
cv2.setNumThreads(1)


@lru_cache(maxsize=1)
def _alpha():
    path = Path(__file__).parent / "assets/gemini_watermark/current_96.png"
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB")).max(axis=2).astype(np.float32) / 255


def _gray(image):
    return cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY).astype(np.float32) / 255


def _grad(image):
    return cv2.Sobel(image, cv2.CV_32F, 1, 0), cv2.Sobel(image, cv2.CV_32F, 0, 1)


def _edge_fit(patch, template, weights):
    # Direction alone can favor an oversized outline. Also check the gradient
    # magnitude predicted by a white alpha overlay on the observed background.
    tx, ty = _grad(template)
    ix, iy = _grad(patch)
    tm, observed = cv2.magnitude(tx, ty), cv2.magnitude(ix, iy)
    predicted = tm * (1-patch) / (1-template+1e-5)
    cosine = (tx*ix + ty*iy) / (tm*observed+1e-7)
    agreement = np.minimum(observed, predicted) / (np.maximum(observed, predicted)+1e-6)
    return float((weights * agreement * np.maximum(0, cosine)).sum()) / max(float(weights.sum()), 1e-6)


def _edge_evidence(patch, template, weights=None):
    tx, ty = _grad(template)
    ix, iy = _grad(patch)
    tm, im = cv2.magnitude(tx, ty), cv2.magnitude(ix, iy)
    mask = tm > float(tm.max()) * 0.15
    mask[:3, :] = mask[-3:, :] = False
    mask[:, :3] = mask[:, -3:] = False
    if weights is None:
        weights = (1 - cv2.GaussianBlur(patch, (0, 0), 3)) * mask
    total = float(weights.sum())
    cosine = (tx * ix + ty * iy) / (tm * im + 1e-7)
    positive = (cosine > 0.7) & (im > 0.02)
    negative = (cosine < -0.7) & (im > 0.02)
    support = float((weights * positive).sum()) / max(total, 1e-6)
    inverse = float((weights * negative).sum()) / max(total, 1e-6)
    size = patch.shape[0]
    quadrants = 0
    for x, y in ((0, 0), (1, 0), (0, 1), (1, 1)):
        part = np.s_[y*size//2:(y+1)*size//2, x*size//2:(x+1)*size//2]
        weight = float(weights[part].sum())
        if weight >= max(10, total * 0.1) and float((weights * positive)[part].sum()) / weight >= 0.7:
            quadrants += 1
    visible = total >= max(25, int(mask.sum()) * 0.1)
    return support, inverse, quadrants, visible, weights


def detect_corner_mark(path, region):
    """High-pass candidates must also match visible contour directions.

    High-pass correlation alone is insufficient: clothing/legs produce false
    candidates. Require >=75% directional edge agreement in multiple quadrants.
    """
    x0, y0, width, height = region
    with Image.open(path) as image:
        image_width, image_height = image.size
        gray = _gray(image.crop((x0, y0, x0 + width, y0 + height)))
    highpass = gray - cv2.GaussianBlur(gray, (0, 0), 3)
    alpha = _alpha()
    candidates = []
    min_size = max(24, min(64, min(image_width, image_height) // 30))
    min_size = (min_size // 4) * 4
    for size in range(min_size, min(320, width, height) + 1, 4):
        template = cv2.resize(alpha, (size, size), interpolation=cv2.INTER_AREA)
        template_hp = template - cv2.GaussianBlur(template, (0, 0), 3)
        scores = cv2.matchTemplate(highpass, template_hp, cv2.TM_CCOEFF_NORMED)
        # Normalized correlation is numerically unstable on blank white areas.
        mean = cv2.boxFilter(highpass, -1, (size, size), anchor=(0, 0))
        square = cv2.sqrBoxFilter(highpass, -1, (size, size), anchor=(0, 0))
        variance = square - mean*mean
        scores[variance[:scores.shape[0], :scores.shape[1]] < 1e-5] = -1
        for _ in range(2):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < 0.22:
                break
            support, inverse, quadrants, visible, weights = _edge_evidence(
                gray[y:y+size, x:x+size], template
            )
            # Rank by contour evidence, not raw correlation: small clothing
            # details otherwise crowd a larger, partially visible mark out.
            inset = (image_width - x0 - x - size >= max(12, size * 0.5)
                     and image_height - y0 - y - size >= max(12, size * 0.5))
            if inset and visible and quadrants >= 1 and support >= 0.5 and inverse < 0.25:
                candidates.append((_edge_fit(gray[y:y+size, x:x+size], template, weights), x, y, size))
            radius = max(4, size // 3)
            scores[max(0, y-radius):y+radius+1, max(0, x-radius):x+radius+1] = -1
    best, best_rank = None, -1.0
    # Keep a bounded number of independent scale/location candidates.
    for _, x, y, coarse_size in sorted(candidates, reverse=True)[:16]:
        for size in range(max(min_size, coarse_size - 2), min(320, coarse_size + 2) + 1):
            template = cv2.resize(alpha, (size, size), interpolation=cv2.INTER_AREA)
            template_hp = template - cv2.GaussianBlur(template, (0, 0), 3)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    xx, yy = x + dx, y + dy
                    if xx < 0 or yy < 0 or xx + size > width or yy + size > height:
                        continue
                    support, inverse, quadrants, visible, weights = _edge_evidence(
                        gray[yy:yy+size, xx:xx+size], template
                    )
                    if visible and quadrants >= 2 and support >= 0.75 and inverse < 0.15:
                        correlation = float(cv2.matchTemplate(
                            highpass[yy:yy+size, xx:xx+size], template_hp, cv2.TM_CCOEFF_NORMED
                        )[0, 0])
                        rank = _edge_fit(gray[yy:yy+size, xx:xx+size], template, weights)
                        if correlation >= 0.22 and rank >= 0.55 and rank > best_rank:
                            best_rank = rank
                            best = {"region": (x0+xx, y0+yy, size, size), "support": support}
    return best


def restored_edges_are_safe(source, output, region):
    """Reject residual positive marks and newly created dark inverse marks."""
    x, y, width, height = region
    box = (x, y, x+width, y+height)
    with Image.open(source) as original, Image.open(output) as processed:
        before, after = _gray(original.crop(box)), _gray(processed.crop(box))
    template = cv2.resize(_alpha(), (width, height), interpolation=cv2.INTER_AREA)
    support, inverse, _, _, weights = _edge_evidence(before, template)
    remaining, new_inverse, _, _, _ = _edge_evidence(after, template, weights)
    return remaining < support * 0.65 and new_inverse <= max(0.35, inverse + 0.15)

import hashlib
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from src.services.image_watermark_detector import _alpha, detect_corner_mark, restored_edges_are_safe


def sample(tmp_path, size, marked):
    canvas = np.full((760, 1344, 3), 250, dtype=np.float32)
    x, y = 1344 - 3*size, 760 - 3*size
    # The mark crosses a dark subject and nearly white background.
    canvas[:, x+size//2:x+size*2] = [24, 31, 40]
    clean = tmp_path / 'clean.png'
    Image.fromarray(canvas.astype('uint8')).save(clean)
    alpha = cv2.resize(_alpha(), (size, size), interpolation=cv2.INTER_AREA)[..., None]
    if marked:
        roi = canvas[y:y+size, x:x+size]
        canvas[y:y+size, x:x+size] = roi*(1-alpha) + 255*alpha
    source = tmp_path / 'source.png'
    Image.fromarray(canvas.astype('uint8')).save(source)
    return source, clean, (x, y, size, size)


@pytest.mark.parametrize('size', [48, 96, 144])
def test_partial_visibility_locates_true_outline_without_lowering_global_threshold(tmp_path, size):
    source, clean, expected = sample(tmp_path, size, True)
    found = detect_corner_mark(source, (744, 160, 600, 600))
    assert found is not None and found['support'] >= .75
    assert all(abs(a-b) <= 2 for a,b in zip(found['region'], expected))
    assert restored_edges_are_safe(source, clean, found['region'])


def test_subject_boundary_without_mark_does_not_match(tmp_path):
    source, _, _ = sample(tmp_path, 96, False)
    assert detect_corner_mark(source, (744, 160, 600, 600)) is None


def test_inverse_mark_or_unmodified_output_rejected(tmp_path):
    source, clean, region = sample(tmp_path, 96, True)
    assert not restored_edges_are_safe(source, source, region)
    x, y, width, height = region
    with Image.open(clean) as image:
        inverse = np.asarray(image).astype(np.float32)
    alpha = cv2.resize(_alpha(), (width, height), interpolation=cv2.INTER_AREA)[..., None]
    inverse[y:y+height, x:x+width] *= (1-alpha)
    output = tmp_path / 'inverse.png'
    Image.fromarray(inverse.astype('uint8')).save(output)
    assert not restored_edges_are_safe(source, output, region)


def test_upstream_template_keeps_original_license_and_digest():
    root = Path(__file__).parents[1] / 'src/services/assets/gemini_watermark'
    assert hashlib.sha256((root/'current_96.png').read_bytes()).hexdigest() == '3911f3b68b3083096326cee24f09868ec87f8d39d248e97057cd14ee838c5552'
    assert 'Permission is hereby granted' in (root/'LICENSE').read_text()

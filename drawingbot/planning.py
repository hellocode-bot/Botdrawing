"""Image analysis, perceptual color matching, and stroke-preview generation."""

import math
import random

import cv2
import numpy as np
from PIL import Image, ImageOps

from .config import (
    AUTO_LINE_WIDTHS,
    LINE_WIDTH_RANGES,
    PAINT_PALETTE,
    PAINT_PALETTE_BY_NAME,
    QUALITY,
    STYLES,
)

# Precompute CIELAB coordinates for every MS Paint toolbar swatch
_PALETTE_NAMES = [name for name, _ in PAINT_PALETTE]
_PALETTE_BGR = np.array([bgr for _, bgr in PAINT_PALETTE], dtype=np.uint8)
_PALETTE_LAB = cv2.cvtColor(
    _PALETTE_BGR.reshape(-1, 1, 3), cv2.COLOR_BGR2LAB
).reshape(-1, 3).astype(np.float32)


def adaptive_line_width(stage, points, image_width, image_height):
    """Estimate a Paint brush size from stroke geometry and drawing stage.

    Short, fine, or high-complexity strokes become thinner; long simple fills
    stay a bit thicker. Detail stages are clamped to 1px for accuracy.
    """
    if points is None or len(points) < 2:
        return AUTO_LINE_WIDTHS.get(stage, 1)

    points = np.asarray(points, dtype=np.float32)
    segments = np.diff(points, axis=0)
    segment_lengths = np.linalg.norm(segments, axis=1)
    path_length = float(np.sum(segment_lengths))
    if path_length <= 0:
        return AUTO_LINE_WIDTHS.get(stage, 1)

    diagonal = math.hypot(image_width, image_height)
    normalized_length = path_length / max(diagonal, 1.0)
    median_segment = float(np.median(segment_lengths))
    mean_segment = float(np.mean(segment_lengths))
    normalized_segment = median_segment / max(diagonal, 1.0)
    bounds = np.ptp(points, axis=0)
    bounding_span = max(float(np.linalg.norm(bounds)), 1.0)
    complexity = path_length / bounding_span

    base = AUTO_LINE_WIDTHS.get(stage, 1)
    minimum, maximum = LINE_WIDTH_RANGES.get(stage, (1, 3))

    # Prefer thinner lines for short paths, tiny segments, or wiggly detail
    if (
        normalized_length < 0.022
        or normalized_segment < 0.0025
        or complexity > 2.0
        or path_length < 28
        or mean_segment < 2.5
    ):
        adjustment = -2 if stage in (3, 4, 5, 8) else -1
    elif (
        normalized_length < 0.055
        or normalized_segment < 0.006
        or complexity > 1.45
    ):
        adjustment = -1
    elif (
        normalized_length > 0.14
        or (normalized_segment > 0.02 and complexity < 1.25)
    ):
        adjustment = 1
    else:
        adjustment = 0

    # Never thicken true detail / focal stages
    if stage in (4, 5, 8):
        maximum = min(maximum, 1)
        base = min(base, 1)

    return int(min(maximum, max(minimum, base + adjustment)))

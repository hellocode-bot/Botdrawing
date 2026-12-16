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


def _path_direction(path):
    if len(path) < 2:
        return np.array([1.0, 0.0])
    vec = path[-1] - path[0]
    norm = np.linalg.norm(vec)
    if norm < 1e-6:
        return np.array([1.0, 0.0])
    return vec / norm


def _order_paths(paths, limit=4500):
    """Order paths greedily by nearest endpoint and compatible direction."""
    paths = sorted(paths, key=len, reverse=True)[:limit]
    if not paths:
        return []
    cleaned = []
    for path in paths:
        path = np.asarray(path, dtype=np.float64)
        if len(path) >= 2:
            keep = np.r_[True, np.linalg.norm(
                np.diff(path, axis=0), axis=1) >= 0.5]
            path = path[keep]
            if len(path) >= 2:
                cleaned.append(path)
    paths = cleaned
    if not paths:
        return []

    starts = np.array([p[0] for p in paths], float)
    ends = np.array([p[-1] for p in paths], float)
    dirs = np.array([_path_direction(p) for p in paths], float)
    used = np.zeros(len(paths), bool)
    cur = np.array([0.0, 0.0])
    cur_dir = np.array([1.0, 0.0])
    out = []

    for _ in range(len(paths)):
        ds = np.linalg.norm(starts - cur, axis=1)
        de = np.linalg.norm(ends - cur, axis=1)
        dir_cost_s = 1.0 - np.clip(np.sum(dirs * cur_dir, axis=1), -1, 1)
        dir_cost_e = 1.0 - np.clip(np.sum(-dirs * cur_dir, axis=1), -1, 1)
        cost_s = ds + 16.0 * dir_cost_s
        cost_e = de + 16.0 * dir_cost_e
        cost_s[used] = cost_e[used] = 1e18
        i = int(np.argmin(np.minimum(cost_s, cost_e)))
        if cost_s[i] <= cost_e[i]:
            path = paths[i]
            cur_dir = dirs[i]
        else:
            path = paths[i][::-1]
            cur_dir = -dirs[i]
        used[i] = True
        cur = path[-1].astype(float)
        out.append(path.astype(float))
    return out


def _smooth_path(points, iterations=1, strength=0.16):
    points = np.asarray(points, dtype=np.float32)
    if len(points) < 3:
        return points.astype(np.float64)
    for _ in range(iterations):
        if len(points) < 3:
            break
        smoothed = [points[0]]
        for start, end in zip(points[:-1], points[1:]):
            smoothed.append(start * (1 - strength) + end * strength)
            smoothed.append(start * strength + end * (1 - strength))
        smoothed.append(points[-1])
        points = np.asarray(smoothed, dtype=np.float32)
    return points.astype(np.float64)


def _add_hand_wobble(points, amplitude=0.12):
    points = np.asarray(points, dtype=np.float64)
    if len(points) < 4 or amplitude <= 0:
        return points
    segments = np.diff(points, axis=0)
    lengths = np.linalg.norm(segments, axis=1)
    normals = np.zeros_like(segments)
    for i, (dx, dy) in enumerate(segments):
        length = lengths[i]
        if length > 1e-6:
            normals[i] = (-dy / length, dx / length)
    n = len(points)
    noise = np.zeros(n)
    noise[1:-1] = np.random.normal(0, amplitude, n - 2)
    noise[1:-1] = 0.25 * noise[:-2] + 0.5 * noise[1:-1] + 0.25 * noise[2:]
    result = points.copy()
    for i in range(1, n - 1):
        nrm = normals[i - 1] if i - 1 < len(normals) else normals[-1]
        if i < len(normals):
            nrm = 0.5 * nrm + 0.5 * normals[i]
        result[i] += nrm * noise[i]
    return result


def _contour_paths(edges, min_len, eps, wobble=0.10, smooth_iters=1):
    contours, _ = cv2.findContours(
        edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    result = []
    for contour in contours:
        if len(contour) >= min_len:
            approx = cv2.approxPolyDP(
                contour, max(0.35, eps), False).reshape(-1, 2)
            if len(approx) >= 2:
                smoothed = _smooth_path(
                    approx, iterations=smooth_iters, strength=0.12)
                # Allow shorter detail strokes; only wobble longer paths lightly
                if len(smoothed) >= 4 and wobble > 0:
                    smoothed = _add_hand_wobble(smoothed, amplitude=wobble)
                length = np.sum(np.linalg.norm(
                    np.diff(smoothed, axis=0), axis=1))
                if length >= 2.5:
                    result.append(smoothed)
    return _order_paths(result)


def _adaptive_canny(gray, sigma=0.33):
    v = float(np.median(gray))
    lower = int(max(8, (1.0 - sigma) * v))
    upper = int(min(255, max(lower + 28, (1.0 + sigma) * v)))
    return lower, upper

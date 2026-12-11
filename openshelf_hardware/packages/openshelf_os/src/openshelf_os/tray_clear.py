"""Tool camera check that a placed tray did not come back with the tool.

With the tool retracted, the front edge of the tool platform runs across the bottom of the tool
camera's frame: dark gap above, lit platform below. A tray dragged back onto the platform covers
that edge. The check splits the edge into column bins and requires each bin to show a
dark-to-bright step on its calibrated row; the verdict is `blocked` when too many bins, or a long
enough run of them, lose it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import cv2
import numpy as np

Verdict = Literal["clear", "blocked", "unknown"]

# A frame this dark or flat is a covered, failed or switching camera, not a tray.
_MIN_FRAME_MEAN = 8.0
_MIN_FRAME_STD = 4.0
_STEP_HALF = 3
# Calibration search band for the platform edge, as fractions of the frame height. The shelf lip
# higher up gives a stronger step that moves with every cell.
CALIBRATION_SEARCH = (0.75, 0.97)


@dataclass
class TrayClearScore:
    verdict: Verdict
    reason: str
    coverage: float = 0.0
    longest_gap: float = 0.0
    bins_ok: list[bool] = field(default_factory=list)
    bins_used: list[bool] = field(default_factory=list)
    bin_rows: list[float] = field(default_factory=list)
    bin_contrast: list[float] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "coverage": round(self.coverage, 3),
            "longest_gap": round(self.longest_gap, 3),
            "bad_bins": [
                i
                for i, (ok, used) in enumerate(zip(self.bins_ok, self.bins_used))
                if used and not ok
            ],
            "bin_contrast": self.bin_contrast,
        }


def _step_profile(gray: np.ndarray, top: int, bottom: int, cfg: Any) -> np.ndarray:
    """Per row and column bin of rows [top, bottom): mean of the 3 rows below minus the 3 above.

    Each bin's columns are averaged first, so a bin's step survives noise and dust a single column
    would not. Row i of the result is image row top + _STEP_HALF + i."""
    width = gray.shape[1]
    left = max(0, int(round(cfg.roi_x0 * width)))
    right = min(width, int(round(cfg.roi_x1 * width)))
    bins = int(cfg.bins)
    roi = gray[top:bottom, left:right].astype(np.float32)
    edges = np.linspace(0, roi.shape[1], bins + 1).astype(int)
    profile = np.stack(
        [roi[:, a:b].mean(axis=1) for a, b in zip(edges[:-1], edges[1:])], axis=1
    )
    profile = cv2.GaussianBlur(profile, (1, 5), 0)
    k = _STEP_HALF
    cumsum = np.vstack([np.zeros((1, bins), np.float32), np.cumsum(profile, axis=0)])
    centers = np.arange(k, profile.shape[0] - k)
    return (cumsum[centers + k] - cumsum[centers]) / k - (
        cumsum[centers] - cumsum[centers - k]
    ) / k


def score(gray: np.ndarray, cfg: Any) -> TrayClearScore:
    """Score one grayscale frame against the calibrated edge. `cfg` is a TrayClearCheck config;
    `edge_rows` hold the edge's row per column bin as fractions of the frame height (the lens
    bends the platform edge and its chamfer steps, so one row does not fit it) and
    `edge_contrast` the step each bin showed on the empty tool."""
    if gray.ndim != 2 or gray.size == 0:
        return TrayClearScore("unknown", "no_frame")
    bins = int(cfg.bins)
    expected = np.asarray(cfg.edge_rows, dtype=np.float64)
    calibrated = np.asarray(cfg.edge_contrast, dtype=np.float64)
    if expected.size != bins or calibrated.size != bins:
        return TrayClearScore("unknown", "not_calibrated")
    if float(gray.mean()) < _MIN_FRAME_MEAN or float(gray.std()) < _MIN_FRAME_STD:
        return TrayClearScore("unknown", "camera_blind")

    height, width = gray.shape
    k = _STEP_HALF
    # Only the step on each bin's calibrated row counts. A tray resting on the platform covers
    # that row and has its own dark-to-bright end some rows lower, which must not pass for the
    # platform edge.
    band_lo = np.round((expected - cfg.edge_row_tolerance) * height).astype(int)
    band_hi = np.round((expected + cfg.edge_row_tolerance) * height).astype(int)
    top = max(0, int(band_lo.min()) - k - 2)
    bottom = min(height, int(band_hi.max()) + k + 3)
    if (cfg.roi_x1 - cfg.roi_x0) * width < bins or bottom - top < 2 * k + 3:
        return TrayClearScore("unknown", "roi_too_small")

    step = _step_profile(gray, top, bottom, cfg)
    image_rows = np.arange(step.shape[0])[:, None] + top + k
    in_band = (image_rows >= band_lo[None, :]) & (image_rows <= band_hi[None, :])
    peak_index = np.where(in_band, step, -np.inf).argmax(axis=0)
    peak = step[peak_index, np.arange(bins)]
    bin_rows = (peak_index + top + k) / height

    # Bins the empty tool itself barely showed (chamfered ends, a cable) would fail at random.
    used = calibrated >= 2 * cfg.min_contrast
    used_count = int(used.sum())
    if used_count < max(4, bins // 2):
        return TrayClearScore("unknown", "calibration_too_weak")
    # Each bin is judged against its own empty-tool step. The frame's light factor (the 90th
    # percentile ratio) follows dimmer or brighter light since calibration; the calibrated
    # fraction floor keeps a tray's own texture, which can pass the light-relative test once it
    # covers most bins, from counting as edge.
    ratio = peak / np.maximum(calibrated, 1e-6)
    light = float(np.percentile(ratio[used], 90))
    bins_ok = (
        used
        & (peak >= cfg.min_contrast)
        & (
            ratio
            >= max(cfg.calibrated_contrast_fraction, cfg.relative_contrast * light)
        )
    )

    coverage = int(bins_ok.sum()) / used_count
    longest = run = 0
    for ok, is_used in zip(bins_ok, used):
        if not is_used:
            continue
        run = 0 if ok else run + 1
        longest = max(longest, run)
    longest_gap = longest / used_count

    blocked = coverage < cfg.min_coverage or longest_gap > cfg.max_gap
    return TrayClearScore(
        verdict="blocked" if blocked else "clear",
        reason="edge_interrupted" if blocked else "edge_continuous",
        coverage=coverage,
        longest_gap=longest_gap,
        bins_ok=bins_ok.tolist(),
        bins_used=used.tolist(),
        bin_rows=bin_rows.tolist(),
        bin_contrast=[round(float(v), 1) for v in peak],
    )


def calibrate(
    frames: list[np.ndarray], cfg: Any
) -> tuple[list[float], list[float]] | None:
    """Per-bin edge rows (fractions of the frame height) and step strengths from frames of the
    empty, retracted tool: each bin's strongest dark-to-bright step in the search band, median
    over the frames. None when the frames show no edge across most bins."""
    rows_per_frame = []
    contrast_per_frame = []
    for gray in frames:
        if gray.ndim != 2 or float(gray.std()) < _MIN_FRAME_STD:
            return None
        height = gray.shape[0]
        top = int(CALIBRATION_SEARCH[0] * height)
        step = _step_profile(gray, top, int(CALIBRATION_SEARCH[1] * height), cfg)
        rows_per_frame.append((step.argmax(axis=0) + top + _STEP_HALF) / height)
        contrast_per_frame.append(step.max(axis=0))
    if not rows_per_frame:
        return None
    rows = np.median(np.stack(rows_per_frame), axis=0)
    contrast = np.median(np.stack(contrast_per_frame), axis=0)
    if int((contrast >= 2 * cfg.min_contrast).sum()) < int(0.75 * len(contrast)):
        return None
    return [round(float(r), 5) for r in rows], [round(float(v), 1) for v in contrast]


def annotate(gray: np.ndarray, cfg: Any, result: TrayClearScore) -> np.ndarray:
    """BGR copy of the frame with the calibrated band and each bin's verdict drawn on it."""
    image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    height, width = gray.shape[:2]
    left = int(round(cfg.roi_x0 * width))
    right = int(round(cfg.roi_x1 * width))
    edges = np.linspace(left, right, int(cfg.bins) + 1).astype(int)
    for a, b, expected in zip(edges[:-1], edges[1:], cfg.edge_rows):
        for offset in (-cfg.edge_row_tolerance, cfg.edge_row_tolerance):
            y = int(round((expected + offset) * height))
            cv2.line(image, (int(a), y), (int(b) - 1, y), (255, 200, 0), 1)
    for a, b, ok, used, row in zip(
        edges[:-1], edges[1:], result.bins_ok, result.bins_used, result.bin_rows
    ):
        y = int(round(row * height))
        color = (128, 128, 128) if not used else (0, 220, 0) if ok else (0, 0, 255)
        cv2.line(image, (int(a), y), (int(b) - 1, y), color, 2)
    color = {"clear": (0, 220, 0), "blocked": (0, 0, 255)}.get(
        result.verdict, (0, 200, 255)
    )
    label = f"{result.verdict} {result.reason} cov={result.coverage:.2f} gap={result.longest_gap:.2f}"
    cv2.putText(
        image, label, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA
    )
    cv2.putText(
        image, label, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA
    )
    return image

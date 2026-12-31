"""Tool camera check that a placed tray did not come back with the tool.

With the tool retracted, the front edge of the tool platform runs across the bottom of the tool
camera's frame: dark gap above, lit platform below. A tray dragged back onto the platform covers
that edge. The check splits the edge into column bins and requires each bin to show a
dark-to-bright step on its calibrated row; the verdict is `blocked` when too many bins, or a long
enough run of them, lose it.

A tray can also come partway out of its cell without reaching the platform: it stands proud of the
shelf, past the shelf's front lip, where the next gantry move hits it. The lip is a thin bright line
across the frame above the platform edge, and a tray standing past it hangs its face over it. The
lip check learns the lip's shape across the frame and finds its height in each frame (shelves sit
at slightly different heights in the picture), then requires each bin to show the lip's top or
bottom edge there: an empty shelf behind the lip hides the top edge, a cell label on it the bottom
one, a tray face both. A tray only 3 to 12 mm out hides both too, but its own lower edge lands where
the lip's bottom edge was and passes for it, so more than half the bins must show the top edge.

What stands behind the platform edge can hide it with no tray on the tool: the trays one shelf
below, a lit floor. A tray on the tool covers the lip as well, so an enforced lip in full view, over
a platform surface that looks empty, overrules the edge.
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
# Shelf lip geometry, as fractions of the frame: the band it is searched in, the columns it is
# measured across (inside the tool's side rails) and its bins. Only the bins in LIP_JUDGE, the
# placed tray's own width, are judged: the lip beside it varies with the neighbours (a shelf end,
# an empty cell, a cell label) and a neighbour standing proud is not this place's doing. The
# bins around it still place the lip's height when the placed tray covers all of LIP_JUDGE.
LIP_SEARCH = (0.55, 0.82)
LIP_ROI = (0.22, 0.84)
LIP_BINS = 16
LIP_JUDGE = (0.36, 0.70)
# How far the lip may sit from its learned row (cells differ by about 15 px of 576 on LB4a-9), and
# the row tolerance per bin once the frame's own lip height is known.
LIP_FIND = 0.035
LIP_TOLERANCE = 0.007
# A lip whose top edge shows in this share of the judged bins or less has a tray over it. Staged
# trays on LB4a-6 left at most 0.5 of it in view, seated ones at least 0.62 (LB4a-9).
LIP_TOP_SHARE = 0.5
# The platform's surface just below its edge, as fractions of the frame height from each bin's edge
# row, and how far a bin's brightness may drift from the learned empty platform. Ambient light
# moved LB4a-6's by 0.64 to 1.38.
SURFACE_BAND = (0.012, 0.07)
SURFACE_RATIO = (0.6, 1.4)
# The reason of a clear verdict where the lip overruled a hidden platform edge.
EDGE_OVERRULED = "edge_overruled"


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
    # Share of the judged lip bins showing the lip's top edge; None when it was not learned.
    top_share: float | None = None
    # The shelf lip's own score, when the lip was judged.
    lip: "TrayClearScore | None" = None

    def summary(self) -> dict[str, Any]:
        summary = {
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
        if self.top_share is not None:
            summary["top_share"] = round(self.top_share, 3)
        if self.lip is not None:
            summary["lip"] = {
                key: value
                for key, value in self.lip.summary().items()
                if key != "bin_contrast"
            }
        return summary


def _step_profile(gray: np.ndarray, top: int, bottom: int, cfg: Any) -> np.ndarray:
    return _bin_steps(gray, top, bottom, cfg.roi_x0, cfg.roi_x1, int(cfg.bins))


def _bin_steps(
    gray: np.ndarray, top: int, bottom: int, x0: float, x1: float, bins: int
) -> np.ndarray:
    """Per row and column bin of rows [top, bottom): mean of the 3 rows below minus the 3 above.

    Each bin's columns are averaged first, so a bin's step survives noise and dust a single column
    would not. Row i of the result is image row top + _STEP_HALF + i."""
    width = gray.shape[1]
    left = max(0, int(round(x0 * width)))
    right = min(width, int(round(x1 * width)))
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


def score(
    gray: np.ndarray, cfg: Any, ignore: frozenset[int] = frozenset()
) -> TrayClearScore:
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

    # Bins the empty tool itself barely showed (chamfered ends, a cable) would fail at random, and
    # `ignore` are the bins this cell's own background hides (a shelf peg behind the edge).
    used = (calibrated >= 2 * cfg.min_contrast) & ~np.isin(
        np.arange(bins), list(ignore)
    )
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

    coverage, longest_gap = _coverage(bins_ok, used)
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


def _coverage(bins_ok: np.ndarray, used: np.ndarray) -> tuple[float, float]:
    """Share of used bins that pass, and the longest run of failing used bins as a share."""
    used_count = int(used.sum())
    longest = run = 0
    for ok, is_used in zip(bins_ok, used):
        if not is_used:
            continue
        run = 0 if ok else run + 1
        longest = max(longest, run)
    return int((bins_ok & used).sum()) / used_count, longest / used_count


def _lip_edges(gray: np.ndarray) -> tuple[dict[str, np.ndarray], int]:
    """The lip band's step profile both ways: `top` (dark above, bright lip below) and `bottom`
    (bright lip above, dark shelf front below). Row i is image row base + i."""
    height = gray.shape[0]
    top = int(LIP_SEARCH[0] * height)
    up = _bin_steps(gray, top, int(LIP_SEARCH[1] * height), *LIP_ROI, LIP_BINS)
    return {"top": up, "bottom": -up}, top + _STEP_HALF


LIP_FIELDS = (
    "lip_top_rows",
    "lip_top_contrast",
    "lip_bottom_rows",
    "lip_bottom_contrast",
)


def lip_calibrated(cfg: Any) -> bool:
    return all(len(getattr(cfg, key)) == LIP_BINS for key in LIP_FIELDS)


def calibrate_lip(frames: list[np.ndarray], cfg: Any) -> dict[str, list[float]] | None:
    """The lip's per-bin rows (fractions of the frame height) and step strengths for both edges,
    from post-place frames. Each frame's rows are taken relative to that frame's median row, so
    cells at different heights agree on the lip's shape. None when the frames show no lip."""
    result: dict[str, list[float]] = {}
    for edge in ("top", "bottom"):
        shapes, strengths, heights = [], [], []
        for gray in frames:
            if gray.ndim != 2 or float(gray.std()) < _MIN_FRAME_STD:
                return None
            steps, base = _lip_edges(gray)
            rows = steps[edge].argmax(axis=0) + base
            heights.append(float(np.median(rows)))
            shapes.append(rows - np.median(rows))
            strengths.append(steps[edge].max(axis=0))
        if not shapes:
            return None
        height = frames[0].shape[0]
        rows = (
            float(np.median(heights)) + np.median(np.stack(shapes), axis=0)
        ) / height
        result[f"lip_{edge}_rows"] = [round(float(r), 5) for r in rows]
        result[f"lip_{edge}_contrast"] = [
            round(float(v), 1) for v in np.median(np.stack(strengths), axis=0)
        ]
    bottom = np.asarray(result["lip_bottom_contrast"])
    if int((bottom >= 2 * cfg.min_contrast).sum()) < LIP_BINS // 2:
        return None
    return result


def _judge_lip_edge(
    steps: np.ndarray,
    base: int,
    rows: np.ndarray,
    calibrated: np.ndarray,
    cfg: Any,
    height: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Pass/used per bin for one lip edge and the rows judged, or None when the frame shows the
    edge in too few bins to place it."""
    used = calibrated >= 2 * cfg.min_contrast
    if int(used.sum()) < 4:
        return None
    image_rows = np.arange(steps.shape[0])[:, None] + base
    expected = rows * height
    window = np.where(
        np.abs(image_rows - expected[None, :]) <= LIP_FIND * height, steps, -np.inf
    )
    found = window.argmax(axis=0) + base
    strength = window.max(axis=0) / np.maximum(calibrated, 1e-6)
    # The lip's height in this frame, from the bins that show it best relative to this frame's
    # light, beside the placed tray when they can: a tray standing proud covers the judged bins,
    # and its own lower edge there must not set the height it is judged at.
    strong = used & (strength >= 0.5 * float(np.percentile(strength[used], 90)))
    beside = strong & ~_lip_judged_bins()
    if int(beside.sum()) >= 3:
        strong = beside
    elif int(strong.sum()) < max(3, int(used.sum()) // 4):
        return None
    judged = expected + float(np.median((found - expected)[strong]))
    near = np.abs(image_rows - judged[None, :]) <= max(2.0, LIP_TOLERANCE * height)
    peak = np.where(near, steps, -np.inf).max(axis=0)
    ratio = peak / np.maximum(calibrated, 1e-6)
    light = float(np.percentile(ratio[used], 90))
    ok = (
        used
        & (peak >= cfg.min_contrast)
        & (
            ratio
            >= max(cfg.calibrated_contrast_fraction, cfg.relative_contrast * light)
        )
    )
    return ok, used, judged / height


def _lip_judged_bins() -> np.ndarray:
    edges = np.linspace(LIP_ROI[0], LIP_ROI[1], LIP_BINS + 1)
    centers = (edges[:-1] + edges[1:]) / 2
    return (centers >= LIP_JUDGE[0]) & (centers <= LIP_JUDGE[1])


def score_lip(gray: np.ndarray, cfg: Any) -> TrayClearScore:
    """Score the shelf lip in one post-place frame: blocked when a tray face hangs over it."""
    if gray.ndim != 2 or gray.size == 0:
        return TrayClearScore("unknown", "no_frame")
    if lip_calibrated(cfg) is False:
        return TrayClearScore("unknown", "lip_not_calibrated")
    if float(gray.mean()) < _MIN_FRAME_MEAN or float(gray.std()) < _MIN_FRAME_STD:
        return TrayClearScore("unknown", "camera_blind")
    height = gray.shape[0]
    steps, base = _lip_edges(gray)
    judged = [
        _judge_lip_edge(
            steps[edge],
            base,
            np.asarray(getattr(cfg, f"lip_{edge}_rows"), dtype=np.float64),
            np.asarray(getattr(cfg, f"lip_{edge}_contrast"), dtype=np.float64),
            cfg,
            height,
        )
        for edge in ("top", "bottom")
    ]
    top_share = _lip_top_share(judged[0], cfg)
    judged = [j for j in judged if j is not None]
    if not judged:
        return TrayClearScore("unknown", "lip_not_found")
    ok = np.logical_or.reduce([j[0] for j in judged])
    used = np.logical_or.reduce([j[1] for j in judged]) & _lip_judged_bins()
    if int(used.sum()) < 4:
        return TrayClearScore("unknown", "lip_not_found")
    coverage, longest_gap = _coverage(ok, used)
    blocked = (
        coverage < cfg.min_coverage
        or longest_gap > cfg.max_gap
        or (top_share is not None and top_share <= LIP_TOP_SHARE)
    )
    return TrayClearScore(
        verdict="blocked" if blocked else "clear",
        reason="lip_interrupted" if blocked else "lip_continuous",
        coverage=coverage,
        longest_gap=longest_gap,
        bins_ok=ok.tolist(),
        bins_used=used.tolist(),
        bin_rows=judged[-1][2].tolist(),
        top_share=top_share,
    )


def _lip_top_share(
    top: tuple[np.ndarray, np.ndarray, np.ndarray] | None, cfg: Any
) -> float | None:
    """Share of the judged bins showing the lip's top edge, 0 when the frame does not show that
    edge at all. None when too few of those bins learned it to tell."""
    learned = np.asarray(cfg.lip_top_contrast, dtype=np.float64)
    used = (learned >= 2 * cfg.min_contrast) & _lip_judged_bins()
    if int(used.sum()) < 4:
        return None
    return 0.0 if top is None else _coverage(top[0], used)[0]


def platform_surface(gray: np.ndarray, cfg: Any) -> list[float] | None:
    """Mean brightness per column bin of the platform just below its learned edge."""
    bins = int(cfg.bins)
    if gray.ndim != 2 or len(cfg.edge_rows) != bins:
        return None
    height, width = gray.shape
    edges = np.linspace(cfg.roi_x0 * width, cfg.roi_x1 * width, bins + 1).astype(int)
    values = []
    for row, a, b in zip(cfg.edge_rows, edges[:-1], edges[1:]):
        top = int((row + SURFACE_BAND[0]) * height)
        bottom = min(height, int((row + SURFACE_BAND[1]) * height))
        if bottom <= top or b <= a:
            return None
        values.append(round(float(gray[top:bottom, a:b].mean()), 1))
    return values


def surface_empty(gray: np.ndarray, cfg: Any) -> bool:
    """Whether every bin of the platform's surface looks like the learned empty platform. False
    until that is learned."""
    learned = np.asarray(cfg.platform_surface, dtype=np.float64)
    current = platform_surface(gray, cfg)
    if current is None or learned.size != len(current):
        return False
    ratio = np.asarray(current) / np.maximum(learned, 1.0)
    return bool(((ratio >= SURFACE_RATIO[0]) & (ratio <= SURFACE_RATIO[1])).all())


def judge(
    gray: np.ndarray,
    cfg: Any,
    *,
    lip: Literal["off", "shadow", "enforce"],
    ignore: frozenset[int] = frozenset(),
) -> TrayClearScore:
    """The platform edge's score, and unless `lip` is off the shelf lip's too: blocked when either
    is. A lip that cannot be judged makes a clear platform unknown only when the lip is enforced;
    in shadow it is reported in `lip` and changes nothing.

    An enforced lip with its whole top edge in view overrules a blocked platform edge
    (`edge_overruled`) while the platform's surface looks empty: a tray on the tool hides the lip,
    and anything lying flat on the platform changes its surface."""
    platform = score(gray, cfg, ignore)
    if lip == "off" or (platform.verdict == "blocked" and lip == "shadow"):
        return platform
    shelf = score_lip(gray, cfg)
    if platform.verdict == "blocked":
        platform.lip = shelf
        if (
            shelf.verdict == "clear"
            and shelf.top_share == 1.0
            and surface_empty(gray, cfg)
        ):
            platform.verdict, platform.reason = "clear", EDGE_OVERRULED
        return platform
    if shelf.verdict == "blocked":
        return TrayClearScore(
            "blocked",
            "lip_interrupted",
            platform.coverage,
            platform.longest_gap,
            platform.bins_ok,
            platform.bins_used,
            platform.bin_rows,
            platform.bin_contrast,
            lip=shelf,
        )
    platform.lip = shelf
    if lip == "enforce" and platform.verdict == "clear" and shelf.verdict == "unknown":
        platform.verdict, platform.reason = "unknown", shelf.reason
    return platform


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
    if result.lip is not None and result.lip.bins_used:
        lip_edges = np.linspace(
            LIP_ROI[0] * width, LIP_ROI[1] * width, LIP_BINS + 1
        ).astype(int)
        for a, b, ok, used, row in zip(
            lip_edges[:-1],
            lip_edges[1:],
            result.lip.bins_ok,
            result.lip.bins_used,
            result.lip.bin_rows,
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

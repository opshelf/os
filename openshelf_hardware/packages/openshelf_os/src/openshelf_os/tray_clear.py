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
below, a lit floor. A full-size tray on the tool covers the lip as well, but a short one or a loose
item may not, so an enforced lip in full view overrules the edge only while the platform just below
it matches a learned picture of the bare one: the shading under its edge, its marks and reflections,
all in place because camera and platform are both fixed to the tool. An object reaching less than
about 8 mm onto the platform can still pass; no tray rests on it by so little.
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
# How far the lip may sit from its learned row (cells differ by about 20 px of 576 on LB4a-9), and
# the row tolerance per bin once the frame's own lip height is known.
LIP_FIND = 0.05
LIP_TOLERANCE = 0.007
# A lip whose top edge shows in this share of the judged bins or less has a tray over it. Staged
# trays on LB4a-6 left at most 0.5 of it in view, seated ones at least 0.62 (LB4a-9).
LIP_TOP_SHARE = 0.5
# The share that lets the lip overrule the platform edge. A shelf end behind the tray's side can
# take one of the eight judged bins (LB4a-6 F:6:0).
OVERRULE_TOP_SHARE = 0.75
# The lip beside a pale tray can show two to three times its learned strength. Past this factor that
# is not the frame's light, and must not raise what the bins under the tray have to show.
LIP_LIGHT_MAX = 1.5
# The platform strip below the learned edge that must match the bare platform: its first row below
# the edge and its last row as fractions of the frame height, and its tiles across.
PLATFORM_BELOW_EDGE = 0.0105
PLATFORM_BOTTOM = 0.985
PLATFORM_TILES = 6
PLATFORM_MIN_ROWS = 16
# Every tile but one must correlate this well with the bare platform's fine detail. In 1,699
# pictures of a covered LB4a-6 platform the second-worst tile reached 0.2 at most (full-size trays,
# which the lip catches, aside); on the empty tool it is mostly above 0.5.
PLATFORM_MATCH = 0.3
# The same match is also required on the strip's first rows alone, as a fraction of the frame
# height (24 rows of 576). Over the whole strip an item covering only its upper part still
# correlates at about the root of the share left bare; whatever reaches the platform from the
# shelf crosses these rows.
PLATFORM_TOP = 0.0417
# How far each bin's brightness may drift from the bare platform's, relative to the whole strip's.
PLATFORM_EVENNESS = (0.7, 1.3)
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


def _lip_offsets(
    steps: np.ndarray,
    base: int,
    rows: np.ndarray,
    calibrated: np.ndarray,
    cfg: Any,
    height: int,
) -> np.ndarray:
    """How far each bin that shows this edge well sits from its learned row, in pixels. Empty when
    too few bins show it to place the lip by."""
    used = calibrated >= 2 * cfg.min_contrast
    if int(used.sum()) < 4:
        return np.empty(0)
    image_rows = np.arange(steps.shape[0])[:, None] + base
    expected = rows * height
    window = np.where(
        np.abs(image_rows - expected[None, :]) <= LIP_FIND * height, steps, -np.inf
    )
    offsets = window.argmax(axis=0) + base - expected
    strength = window.max(axis=0) / np.maximum(calibrated, 1e-6)
    # Relative to this frame's light, and beside the placed tray when they can: a tray standing
    # proud covers the judged bins, and its own lower edge there must not set the height.
    strong = used & (strength >= 0.5 * float(np.percentile(strength[used], 90)))
    beside = strong & ~_lip_judged_bins()
    if int(beside.sum()) >= 3:
        return offsets[beside]
    if int(strong.sum()) < max(3, int(used.sum()) // 4):
        return np.empty(0)
    return offsets[strong]


def _lip_height(offsets: np.ndarray, height: int) -> float | None:
    """The lip's offset from its learned rows in this frame: both edges move together, so it is
    where most of their bins agree, and a bin that caught another line counts for nothing."""
    if offsets.size == 0:
        return None
    near = np.abs(offsets[:, None] - offsets[None, :]) <= LIP_TOLERANCE * height
    return float(np.median(offsets[near[near.sum(axis=1).argmax()]]))


def _judge_lip_edge(
    steps: np.ndarray,
    base: int,
    rows: np.ndarray,
    calibrated: np.ndarray,
    cfg: Any,
    height: int,
    offset: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Pass/used per bin for one lip edge and the rows judged, or None when it was not learned."""
    used = calibrated >= 2 * cfg.min_contrast
    if int(used.sum()) < 4:
        return None
    image_rows = np.arange(steps.shape[0])[:, None] + base
    judged = rows * height + offset
    near = np.abs(image_rows - judged[None, :]) <= max(2.0, LIP_TOLERANCE * height)
    peak = np.where(near, steps, -np.inf).max(axis=0)
    ratio = peak / np.maximum(calibrated, 1e-6)
    light = min(LIP_LIGHT_MAX, float(np.percentile(ratio[used], 90)))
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
    learned = [
        (
            steps[edge],
            base,
            np.asarray(getattr(cfg, f"lip_{edge}_rows"), dtype=np.float64),
            np.asarray(getattr(cfg, f"lip_{edge}_contrast"), dtype=np.float64),
            cfg,
            height,
        )
        for edge in ("top", "bottom")
    ]
    offset = _lip_height(np.concatenate([_lip_offsets(*e) for e in learned]), height)
    if offset is None:
        return TrayClearScore("unknown", "lip_not_found")
    judged = [_judge_lip_edge(*edge, offset) for edge in learned]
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
    """Share of the judged bins showing the lip's top edge. None when too few of them learned it to
    tell."""
    learned = np.asarray(cfg.lip_top_contrast, dtype=np.float64)
    used = (learned >= 2 * cfg.min_contrast) & _lip_judged_bins()
    if top is None or int(used.sum()) < 4:
        return None
    return _coverage(top[0], used)[0]


def platform_strip(gray: np.ndarray, cfg: Any) -> np.ndarray | None:
    """The platform below its learned edge, cut out along the edge's bend."""
    bins = int(cfg.bins)
    if gray.ndim != 2 or len(cfg.edge_rows) != bins:
        return None
    height, width = gray.shape
    columns = np.arange(int(cfg.roi_x0 * width), int(cfg.roi_x1 * width))
    if columns.size < bins:
        return None
    position = (columns / width - cfg.roi_x0) / (cfg.roi_x1 - cfg.roi_x0) * bins - 0.5
    below = PLATFORM_BELOW_EDGE * height
    first = (
        np.interp(position, np.arange(bins), cfg.edge_rows) * height + below
    ).astype(int)
    rows = int((PLATFORM_BOTTOM - max(cfg.edge_rows)) * height - below)
    if rows < PLATFORM_MIN_ROWS:
        return None
    return gray[first[None, :] + np.arange(rows)[:, None], columns[None, :]]


def _fine_detail(strip: np.ndarray) -> np.ndarray:
    """What is left of the strip without its shading and its pixel noise."""
    strip = strip.astype(np.float32)
    return cv2.GaussianBlur(strip, (0, 0), 1) - cv2.GaussianBlur(strip, (0, 0), 6)


def _second_worst_tile(detail: np.ndarray, learned: np.ndarray) -> float:
    """The correlation of the second-worst of the tiles across, so that one tile may differ: a
    reflection, or an item seen past the platform's end."""
    matches = []
    for tile, bare in zip(
        np.array_split(detail, PLATFORM_TILES, axis=1),
        np.array_split(learned, PLATFORM_TILES, axis=1),
    ):
        tile, bare = tile - tile.mean(), bare - bare.mean()
        norm = float(np.sqrt((tile**2).sum() * (bare**2).sum()))
        matches.append(float((tile * bare).sum()) / max(norm, 1e-6))
    return sorted(matches)[1]


def platform_bare(gray: np.ndarray, cfg: Any, bare: np.ndarray | None) -> bool:
    """Whether the platform below its edge shows the same surface as `bare`, a platform_strip of
    the empty tool. False without one."""
    strip = platform_strip(gray, cfg)
    if strip is None or bare is None or bare.shape != strip.shape:
        return False
    detail, learned = _fine_detail(strip), _fine_detail(bare)
    top = int(PLATFORM_TOP * gray.shape[0])
    if not all(
        _second_worst_tile(detail[:rows], learned[:rows]) >= PLATFORM_MATCH
        for rows in (None, top)
    ):
        return False
    light = np.array(
        [
            now.mean() / max(float(then.mean()), 1.0)
            for now, then in zip(
                np.array_split(strip, int(cfg.bins), axis=1),
                np.array_split(bare, int(cfg.bins), axis=1),
            )
        ]
    )
    light /= max(float(np.median(light)), 1e-6)
    return bool(
        light.min() >= PLATFORM_EVENNESS[0] and light.max() <= PLATFORM_EVENNESS[1]
    )


def judge(
    gray: np.ndarray,
    cfg: Any,
    *,
    lip: Literal["off", "shadow", "enforce"],
    ignore: frozenset[int] = frozenset(),
    bare: np.ndarray | None = None,
) -> TrayClearScore:
    """The platform edge's score, and unless `lip` is off the shelf lip's too: blocked when either
    is. A lip that cannot be judged makes a clear platform unknown only when the lip is enforced;
    in shadow it is reported in `lip` and changes nothing.

    An enforced lip with most of its top edge in view overrules a blocked platform edge
    (`edge_overruled`) while the platform matches `bare`, the empty tool's platform_strip: a
    full-size tray on the tool hides the lip, anything smaller the platform's own surface."""
    platform = score(gray, cfg, ignore)
    if lip == "off" or (platform.verdict == "blocked" and lip == "shadow"):
        return platform
    shelf = score_lip(gray, cfg)
    if platform.verdict == "blocked":
        platform.lip = shelf
        if (
            shelf.verdict == "clear"
            and shelf.top_share is not None
            and shelf.top_share >= OVERRULE_TOP_SHARE
            and platform_bare(gray, cfg, bare)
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

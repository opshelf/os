"""Image comparison and item detection for the IO box camera.

Finds what is new in an input image of the IO box compared with the calibration
image of the empty box, while ignoring the lighting changes
an item causes (its reflections in the glossy walls and floor). The two images
are assumed to line up: the camera is fixed, so recalibrate if it is bumped.

1. **Exposure match.** A bright item makes the camera's auto-exposure darken the
   whole frame. The brightness change is measured where items rarely sit, and
   the calibration image is adjusted to match the input before comparing.
2. **Item area only.** The comparison is limited to the calibrated baseplate
   rectangle, grown by ``REGIONS.mask_margin_px``; the side
   walls, where most reflections land, are ignored. So is the LED strip behind
   the baseplate: it is washed out, so its brightness cannot be matched.
3. **Edges, not brightness.** Broad lighting is removed from both images by
   subtracting a heavily blurred copy (``EDGES.flatten_sigma_px``), the Sobel edge
   strength of each is computed, and the edge maps are compared. Soft
   reflections have weak edges and mostly cancel; item outlines do not.

A dark image has weaker edges than a bright one of the same scene, so edge strength
is scaled to a baseplate brightness of ``EDGES.reference_plate_level``. The thresholds
below then mean the same at any exposure. The edge difference is thresholded at
``EDGES.threshold``.

4. **Item outline.** The binary image is searched for a circle (round bottles,
   caps), then, failing that, a rotated rectangle (square bottles, trays). When
   a circle is found, a square with roughly the same center is looked for around
   it: a round cap on a square bottle. If there is one, it is the result, with
   the circle as its cap. The
   circle's radius, or half the rectangle's shorter side, must be at least
   ``SHAPE.min_size_screw_radii`` times the calibrated screw radius.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, replace

import cv2
import numpy as np

from openshelf_os.config.io_camera import UvcCamConfig
from openshelf_os.iobox.iobox_camera.geometry import Coordinate, DetectedShape
from openshelf_os.iobox.iobox_camera.io_cam_calibration import (
    CENTER_LINE_COLOR,
    RECTANGLE_COLOR,
    _profile_peaks,
)

# Gray level at or above which a pixel counts as washed out (clipped). Such pixels are
# left out of the exposure match, and mark the LED strip.
CLIPPED_LEVEL = 235
# Least fraction of a circle's outline that must lie on binary pixels. Round
# outlines score 0.98-1.00 on the test images; circles traced across a tray reach 0.93.
CIRCLE_MIN_SUPPORT = 0.96


@dataclass(frozen=True)
class CompareRegions:
    """Parts of the image used in the comparison, in pixels from the calibrated baseplate."""

    # Rows above and below the baseplate's back edge used to compare exposure.
    exposure_strip_px: tuple[int, int] = (30, 50)
    # How far the item-area mask extends beyond the baseplate rectangle, so tall items
    # (which look larger, being closer to the camera) and items at the front edge (large
    # bottles, trays overhang it by about 30-40 px) still fit.
    mask_margin_px: int = 40
    # The LED strip is the washed-out pixels above this many rows below the baseplate's
    # back edge; they are grown by a square kernel of led_strip_grow_px and ignored.
    # Washed-out spots on the baseplate (screws, hole) stay in: leaving them out cuts
    # gaps in the outlines of items that cover them.
    led_strip_below_px: int = 10
    led_strip_grow_px: int = 9


@dataclass(frozen=True)
class EdgeComparison:
    """How the lighting-free edges of the two images are compared."""

    # Sigma of the blur whose subtraction removes broad lighting; larger than the
    # finest reflection blobs, smaller than the image.
    flatten_sigma_px: float = 25.0
    # Baseplate gray level that edge strengths are scaled to. It is about the level of the
    # test images the thresholds were set on.
    reference_plate_level: float = 165.0
    # Edge-difference strength at or above which a pixel counts as new.
    threshold: float = 40.0
    # Calibration-image edge strength at or above which an edge counts as part of the
    # empty box (panel sides, handle bar, front edge), and how far (square kernel,
    # pixels) those edges are grown. Binary pixels there may be the box itself rather
    # than an item, so they cannot propose a rectangle side.
    static_threshold: float = 60.0
    static_grow_px: int = 7


@dataclass(frozen=True)
class ShapeSearch:
    """Settings shared by every search for an item outline in the binary image."""

    # A circle's radius, or half a rectangle's shorter side, must be at least this many
    # times the calibrated screw radius.
    min_size_screw_radii: float = 2.0
    # Binary pixels are grown by this kernel (pixels) before checking how much of a
    # candidate outline they cover, so an outline a pixel or two off still counts.
    support_grow_px: int = 5


@dataclass(frozen=True)
class RectangleSearch:
    """The search for a rotated rectangle: square bottles, trays."""

    # Least fraction of the outline (away from static edges) on binary pixels, and the
    # least fraction of the outline that must be away from them.
    min_support: float = 0.8
    min_free: float = 0.6
    # Rectangles are ranked by covered outline points minus this many times the
    # uncovered ones: large enough that a partly covered outline loses to the item,
    # small enough that the whole item beats one of its own compartments.
    miss_penalty: float = 2.0
    # Rotations searched, in degrees; 90 degrees covers every rotation. The search for a
    # square body around a cap uses them too.
    angles_deg: tuple[int, ...] = tuple(range(-44, 46, 2))
    # Candidate sides per axis and rotation, and the least spacing between them.
    sides_per_axis: int = 10
    side_separation_px: int = 6


@dataclass(frozen=True)
class BodySearch:
    """The search for a square bottle body around a round cap.

    The cap says where to look, so much fainter edges count than in the binary image:
    bodies can be nearly as gray as the baseplate.
    """

    edge_threshold: float = 12.0
    # Half the body's side, as a multiple of the cap radius, and the furthest its
    # center may be from the cap's, as a fraction of the cap radius. Real bodies on the
    # test images are within 0.07.
    half_side_radii: tuple[float, float] = (1.15, 1.6)
    max_center_offset_radii: float = 0.12
    # Pixels around the cap that are ignored: its bright edge is blurred (and ringed by
    # JPEG compression) there, which would pass for the sides of a tight square.
    cap_clearance_px: int = 12
    # Longest allowed ratio of the body's longer side to its shorter one.
    max_aspect: float = 1.1
    # Middle part of each side that is checked; the rest may be a rounded corner.
    straight_fraction: float = 0.75
    # Least fraction of every side (away from static edges) on faint edges, and the
    # least fraction of a side that must be away from them to judge it.
    side_min_support: float = 0.75
    side_min_free: float = 0.3
    # Least brightness step across a side, averaged along it, in gray levels at
    # EDGES.reference_plate_level. It is measured over 2 * step_px pixels, less the change
    # just outside them, so it must be a sharp, straight line: noise averages out, and
    # the soft shadow around a round item is too gradual. Sides of real bodies on the test
    # images score 4.8 or more; false squares around round items score up to 1.8.
    side_min_step: float = 3.0
    step_px: int = 2


@dataclass(frozen=True)
class AnnotationStyle:
    """Colors (BGR) and text size of the detection drawn on a picture."""

    shape_color: tuple[int, int, int] = (0, 255, 0)  # green
    cap_color: tuple[int, int, int] = (255, 255, 0)  # cyan
    centroid_color: tuple[int, int, int] = (0, 0, 255)  # red
    label_color: tuple[int, int, int] = (0, 255, 255)  # yellow
    # Font scale of the measurements; readable when the image is shown at half size.
    label_scale: float = 0.75


REGIONS = CompareRegions()
EDGES = EdgeComparison()
SHAPE = ShapeSearch()
RECTANGLE = RectangleSearch()
BODY = BodySearch()
STYLE = AnnotationStyle()


@dataclass(frozen=True)
class ExposureMatch:
    """Brightness change from the calibration image to the input: ``input = gain * calibration + offset``."""

    gain: float
    offset: float

    def apply(self, gray: np.ndarray) -> np.ndarray:
        return np.clip(self.gain * gray.astype(np.float32) + self.offset, 0, 255)


@dataclass(frozen=True)
class AlignmentImages:
    input: np.ndarray
    # Brightness change applied to the calibration image before comparing.
    exposure: ExposureMatch
    # Item area, without the LED strip: 255 inside, 0 outside.
    mask: np.ndarray
    # |edges(input) - edges(calibration)| after lighting removal, inside the mask; float32.
    edge_difference: np.ndarray
    # input - calibration in gray levels, lightly blurred and scaled to EDGES.reference_plate_level; float32.
    brightness_change: np.ndarray
    # The edge difference thresholded: 255 at or above the threshold, 0 elsewhere.
    binary: np.ndarray
    # Strong edges of the calibration image itself (the empty box), grown: 255 on them.
    static_edges: np.ndarray


def _gray(image: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image


def _exposure_reference(shape: tuple[int, ...], config: UvcCamConfig) -> np.ndarray:
    """Return where brightness is compared: the back edge of the baseplate (bright) and the front wall corners (dark).

    Items rarely cover either, and both are needed to tell a gain from an offset.
    Raises ``ValueError`` when the config has no calibration measurements.
    """
    left, top, right, _ = _baseplate_bounds(config)
    height, width = shape[:2]
    reference = np.zeros((height, width), bool)
    above, below = REGIONS.exposure_strip_px
    reference[max(top - above, 0) : top + below, left + 5 : right - 5] = True
    corner_top, corner_width = round(0.78 * height), round(0.09 * width)
    reference[corner_top:, :corner_width] = True
    reference[corner_top:, width - corner_width :] = True
    return reference


def match_exposure(calibration: np.ndarray, image: np.ndarray, config: UvcCamConfig) -> ExposureMatch:
    """Measure how much brighter or darker ``image`` is than ``calibration`` where neither shows an item.

    Fits a gain and offset to the reference pixels, repeatedly dropping the ones
    that fit worst, so an item or reflection covering part of them does not skew
    it. Raises ``ValueError`` when too few pixels are usable.
    """
    old, new = _gray(calibration).astype(np.float32), _gray(image).astype(np.float32)
    usable = _exposure_reference(old.shape, config) & (old < CLIPPED_LEVEL) & (new < CLIPPED_LEVEL)
    x, y = old[usable], new[usable]
    if x.size < 1000 or float(np.ptp(x)) < 30:
        raise ValueError("too few unclipped reference pixels to match the exposure of the two images")

    keep = np.ones(x.size, bool)
    gain, offset = 1.0, 0.0
    for _ in range(5):
        gain, offset = np.polyfit(x[keep], y[keep], 1)
        error = np.abs(y - gain * x - offset)
        keep = error <= max(3.0, 2.5 * float(np.median(error)))
    return ExposureMatch(float(gain), float(offset))


def _baseplate_bounds(config: UvcCamConfig) -> tuple[int, int, int, int]:
    """Return the calibrated baseplate rectangle as (left, top, right, bottom) pixels."""
    measured = config.calibration_config.measured
    if config.calibration_config.calibrated is False or measured is None:
        raise ValueError("the vision config is not calibrated")
    return (
        round(measured.base_origin_px.x),
        round(measured.base_origin_px.y - measured.base_size_px.y),
        round(measured.base_origin_px.x + measured.base_size_px.x),
        round(measured.base_origin_px.y),
    )


def item_area_mask(shape: tuple[int, ...], config: UvcCamConfig, margin_px: int = REGIONS.mask_margin_px) -> np.ndarray:
    """Return the item-area mask: the calibrated baseplate rectangle grown by ``margin_px``.

    Raises ``ValueError`` when the config has no calibration measurements.
    """
    left, top, right, bottom = _baseplate_bounds(config)
    height, width = shape[:2]
    mask = np.zeros((height, width), np.uint8)
    mask[
        max(top - margin_px, 0) : min(bottom + margin_px, height),
        max(left - margin_px, 0) : min(right + margin_px, width),
    ] = 255
    return mask


def _edge_scale(empty_box: np.ndarray, config: UvcCamConfig) -> float:
    """Return what to multiply edge strengths by, given how bright the empty baseplate is.

    Raises ``ValueError`` when the baseplate is too dark to see anything on it.
    """
    left, top, right, bottom = _baseplate_bounds(config)
    level = float(np.median(empty_box[top:bottom, left:right]))
    if level < 10:
        raise ValueError(f"the baseplate is too dark (gray level {level:.0f})")
    return EDGES.reference_plate_level / level


def lighting_free_edges(image: np.ndarray, sigma_px: float = EDGES.flatten_sigma_px, ksize: int = 3) -> np.ndarray:
    """Return the Sobel edge strength of ``image`` after removing broad lighting.

    Broad lighting (exposure, soft reflections) is removed by subtracting a
    Gaussian blur of the image from itself, leaving only detail smaller than
    about ``sigma_px``. A light 3x3 blur first keeps sensor noise from becoming
    edges. The result is raw gradient magnitude (float32), not stretched.
    """
    gray = _gray(image).astype(np.float32)
    detail = gray - cv2.GaussianBlur(gray, (0, 0), sigma_px)
    detail = cv2.GaussianBlur(detail, (3, 3), 0)
    gx = cv2.Sobel(detail, cv2.CV_32F, 1, 0, ksize=ksize)
    gy = cv2.Sobel(detail, cv2.CV_32F, 0, 1, ksize=ksize)
    return cv2.magnitude(gx, gy)


def compare_to_calibration(
    image: np.ndarray,
    calibration: np.ndarray,
    config: UvcCamConfig,
    *,
    ksize: int = 3,
    margin_px: int = REGIONS.mask_margin_px,
    sigma_px: float = EDGES.flatten_sigma_px,
    threshold: float = EDGES.threshold,
) -> AlignmentImages:
    """Return what is new in ``image`` compared with ``calibration``, ignoring lighting changes.

    Matches the calibration image's exposure to the input first, then compares
    lighting-free edge maps of the two inside the item area, leaving out
    the LED strip, and thresholds the difference. Edge strengths are scaled to
    ``EDGES.reference_plate_level``. Both images must have the
    same size.
    """
    if image.shape[:2] != calibration.shape[:2]:
        raise ValueError(
            f"image size {image.shape[1]}x{image.shape[0]} does not match "
            f"calibration size {calibration.shape[1]}x{calibration.shape[0]}"
        )

    exposure = match_exposure(calibration, image, config)
    matched = exposure.apply(_gray(calibration))

    leds = np.where(_gray(calibration) >= CLIPPED_LEVEL, 255, 0).astype(np.uint8)
    leds[_baseplate_bounds(config)[1] + REGIONS.led_strip_below_px :] = 0
    leds = cv2.dilate(leds, np.ones((REGIONS.led_strip_grow_px, REGIONS.led_strip_grow_px), np.uint8))
    mask = item_area_mask(image.shape, config, margin_px)
    mask[leds > 0] = 0
    # Static edges come from the unadjusted image, so they are the same for every input.
    calibration_edges = lighting_free_edges(calibration, sigma_px, ksize) * _edge_scale(_gray(calibration), config)
    edge_scale = _edge_scale(matched, config)
    brightness_change = cv2.GaussianBlur(_gray(image).astype(np.float32) - matched, (0, 0), 1.2) * edge_scale
    edge_difference = np.abs(
        lighting_free_edges(image, sigma_px, ksize) - lighting_free_edges(matched, sigma_px, ksize)
    ) * edge_scale
    edge_difference[mask == 0] = 0
    binary = np.where(edge_difference >= threshold, 255, 0).astype(np.uint8)
    static_edges = cv2.dilate(
        np.where(calibration_edges >= EDGES.static_threshold, 255, 0).astype(np.uint8),
        np.ones((EDGES.static_grow_px, EDGES.static_grow_px), np.uint8),
    )

    return AlignmentImages(
        input=image,
        exposure=exposure,
        mask=mask,
        edge_difference=edge_difference,
        brightness_change=brightness_change,
        binary=binary,
        static_edges=static_edges,
    )


def min_shape_radius_px(config: UvcCamConfig) -> float:
    """Return the smallest circle radius (or half rectangle side) worth detecting.

    Raises ``ValueError`` when the config predates the screw-radius measurement.
    """
    measured = config.calibration_config.measured
    if measured is None or measured.screw_radius_px is None:
        raise ValueError("the vision config has no screw radius; calibrate the IO camera again")
    return SHAPE.min_size_screw_radii * measured.screw_radius_px


def _covered(grown: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Return which of the points (xs, ys) land on nonzero pixels of ``grown``; outside counts as not."""
    xs = np.round(xs).astype(int)
    ys = np.round(ys).astype(int)
    inside = (xs >= 0) & (xs < grown.shape[1]) & (ys >= 0) & (ys < grown.shape[0])
    hits = np.zeros(xs.shape, bool)
    hits[inside] = grown[ys[inside], xs[inside]] > 0
    return hits


def _circle_points(x: float, y: float, radius: float, count: int = 180) -> tuple[np.ndarray, np.ndarray]:
    angles = np.linspace(0, 2 * np.pi, count, endpoint=False)
    return x + radius * np.cos(angles), y + radius * np.sin(angles)


def find_circle(images: AlignmentImages, min_radius_px: float, *, min_support: float = CIRCLE_MIN_SUPPORT) -> DetectedShape | None:
    """Return the best-covered circle in the binary image inside the item area, or None.

    Hough circles on the (slightly thickened, blurred) binary propose candidates;
    each is refined by a small grid search over center and radius that maximises
    the fraction of its outline lying on binary pixels. The best must reach
    ``min_support``.
    """
    x, y, w, h = cv2.boundingRect(images.mask)
    max_radius = min(w, h) // 2
    if max_radius < min_radius_px:
        return None
    crop = cv2.dilate(images.binary[y : y + h, x : x + w], np.ones((3, 3), np.uint8))
    found = cv2.HoughCircles(
        cv2.GaussianBlur(crop, (5, 5), 1.5),
        cv2.HOUGH_GRADIENT,
        dp=1,
        minDist=10,
        param1=100,
        param2=20,
        minRadius=int(np.ceil(min_radius_px)),
        maxRadius=max_radius,
    )
    if found is None:
        return None

    grown = cv2.dilate(images.binary, np.ones((SHAPE.support_grow_px, SHAPE.support_grow_px), np.uint8))
    steps = range(-6, 7, 2)
    best: tuple[float, float, float, float] | None = None  # support, x, y, radius
    for cx, cy, radius in found[0][:20]:
        for dx, dy, dr in itertools.product(steps, steps, steps):
            r = float(radius) + dr
            if r < min_radius_px:
                continue
            px, py = float(cx) + x + dx, float(cy) + y + dy
            support = float(_covered(grown, *_circle_points(px, py, r)).mean())
            if best is None or support > best[0]:
                best = (support, px, py, r)

    if best is None or best[0] < min_support:
        return None
    support, px, py, r = best
    outline = np.stack(_circle_points(px, py, r, 90), axis=1).round().astype(np.int32)
    return DetectedShape("circle", Coordinate(px, py), outline, support, Coordinate(2 * r, 2 * r))


def _side_points(left: int, top: int, right: int, bottom: int, step: int = 3) -> tuple[np.ndarray, np.ndarray]:
    xs = np.arange(left, right + 1, step)
    ys = np.arange(top, bottom + 1, step)
    return (
        np.concatenate([xs, xs, np.full_like(ys, left), np.full_like(ys, right)]),
        np.concatenate([np.full_like(xs, top), np.full_like(xs, bottom), ys, ys]),
    )


def _profile_sides(profile: np.ndarray, count: int = RECTANGLE.sides_per_axis) -> list[int]:
    return [i for i in _profile_peaks(profile, count, RECTANGLE.side_separation_px) if profile[i] > 0]


def find_rectangle(
    images: AlignmentImages,
    min_half_side_px: float,
    *,
    min_support: float = RECTANGLE.min_support,
    angles_deg: tuple[int, ...] = RECTANGLE.angles_deg,
) -> DetectedShape | None:
    """Return the best-covered rotated rectangle in the binary image inside the item area, or None.

    For each rotation the binary is turned so a rectangle at that angle is
    axis-aligned; rows and columns holding the most binary pixels away from the
    empty box's own edges (plus the most binary pixels overall, for sides that
    run along a box edge) become candidate sides. Every pair of rows with every
    pair of columns is scored on the sample points of its outline that are away
    from box edges: the fraction on binary pixels must reach ``min_support``,
    and among those the outline with the most covered points, less
    ``RECTANGLE.miss_penalty`` per uncovered one, wins.
    """
    x, y, w, h = cv2.boundingRect(images.mask)
    pad = max(w, h) // 4  # room for the corners when rotated
    def padded(image: np.ndarray) -> np.ndarray:
        return cv2.copyMakeBorder(image[y : y + h, x : x + w], pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    binary, static = padded(images.binary), padded(images.static_edges)
    size = (binary.shape[1], binary.shape[0])
    center = (size[0] / 2, size[1] / 2)
    kernel = np.ones((SHAPE.support_grow_px, SHAPE.support_grow_px), np.uint8)
    min_side = 2 * min_half_side_px

    best: tuple[float, float, np.ndarray, tuple[int, int, int, int], int] | None = None  # score, support, matrix, sides, angle
    for angle in angles_deg:
        matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
        turned = cv2.warpAffine(binary, matrix, size, flags=cv2.INTER_NEAREST) > 0
        turned_static = cv2.warpAffine(static, matrix, size, flags=cv2.INTER_NEAREST) > 0
        grown = cv2.dilate(turned.astype(np.uint8), kernel)
        free = turned & ~turned_static
        rows = sorted(set(_profile_sides(free.sum(1))) | set(_profile_sides(turned.sum(1), 6)))
        cols = sorted(set(_profile_sides(free.sum(0))) | set(_profile_sides(turned.sum(0), 6)))
        for top, bottom in itertools.combinations(rows, 2):
            if bottom - top < min_side:
                continue
            for left, right in itertools.combinations(cols, 2):
                if right - left < min_side:
                    continue
                xs, ys = _side_points(left, top, right, bottom)
                away = ~turned_static[ys, xs]
                if away.mean() < RECTANGLE.min_free:
                    continue
                hits = grown[ys, xs][away] > 0
                support = float(hits.mean())
                score = float(hits.sum()) - RECTANGLE.miss_penalty * float((~hits).sum())
                if support >= min_support and (best is None or score > best[0]):
                    best = (score, support, matrix, (left, top, right, bottom), angle)

    if best is None:
        return None
    _, support, matrix, (left, top, right, bottom), angle = best
    corners = np.array([[left, top, 1], [right, top, 1], [right, bottom, 1], [left, bottom, 1]], float)
    outline = corners @ cv2.invertAffineTransform(matrix).T + (x - pad, y - pad)
    cx, cy = outline.mean(axis=0)
    return DetectedShape(
        "rectangle",
        Coordinate(float(cx), float(cy)),
        outline.round().astype(np.int32),
        support,
        Coordinate(float(right - left), float(bottom - top)),
        float(angle),
    )


def _side_steps(
    brightness: np.ndarray, xs: np.ndarray, ys: np.ndarray, outward: np.ndarray, free: np.ndarray
) -> np.ndarray:
    """Return how sharp the brightness step across each line is, averaged along the line.

    Each row of (xs, ys) is one line; consecutive rows are one pixel further along
    ``outward``. Only the ``free`` points count. A step up to a pixel beside a line
    counts for it.
    """
    count = np.maximum(free.sum(axis=1), 1)

    def level(offset: int) -> np.ndarray:
        shifted_x = (xs + offset * outward[0]).astype(np.float32)
        shifted_y = (ys + offset * outward[1]).astype(np.float32)
        values = cv2.remap(brightness, shifted_x, shifted_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        return (values * free).sum(axis=1) / count

    near, far = BODY.step_px, 3 * BODY.step_px
    across = level(near) - level(-near)
    # The same width just outside it, half on each side: what a gradual change would give.
    around = (level(far) - level(near) + level(-near) - level(-far)) / 2
    sharpness = np.abs(across - around)
    padded = np.pad(sharpness, 1, mode="edge")
    return np.max([padded[:-2], sharpness, padded[2:]], axis=0)


def find_body(images: AlignmentImages, cap: DetectedShape) -> DetectedShape | None:
    """Return the square bottle body around the round ``cap``, or None if the item is just round.

    For each rotation, a line parallel to each of the four sides is slid outward
    from the cap, and every distance where it lies on faint edges, with a sharp
    step in brightness across it, is a candidate side. The best-covered set of four
    sides that is roughly square, roughly centered on the cap and larger than it
    wins. Points on the empty box's own edges, or right next to the cap, are not
    counted either way.
    """
    radius = cap.size_px.x / 2
    max_offset = BODY.max_center_offset_radii * radius
    smallest, largest = (2 * factor * radius for factor in BODY.half_side_radii)
    distances = np.arange(np.ceil(smallest / 2 - max_offset), largest / 2 + max_offset + 1)
    half_span = BODY.straight_fraction * smallest / 2
    along = np.arange(-half_span, half_span + 1, 2)

    faint = (images.edge_difference >= BODY.edge_threshold).astype(np.uint8)
    faint = cv2.dilate(faint, np.ones((3, 3), np.uint8))
    usable = ((images.mask > 0) & (images.static_edges == 0)).astype(np.uint8)
    cap_center = (round(cap.center.x), round(cap.center.y))
    cv2.circle(usable, cap_center, round(radius) + BODY.cap_clearance_px, 0, -1)

    best: tuple[float, np.ndarray, tuple[float, float], int] | None = None  # support, corners, size, angle
    for angle in RECTANGLE.angles_deg:
        radians = np.deg2rad(-angle)  # image y points down: negative turns counterclockwise on screen
        right = np.array([np.cos(radians), np.sin(radians)])
        down = np.array([-np.sin(radians), np.cos(radians)])

        sides: list[list[tuple[float, float]]] = []  # per side: (distance from the cap center, support)
        for outward, tangent in ((-right, down), (right, down), (-down, right), (down, right)):
            xs = cap.center.x + distances[:, None] * outward[0] + along * tangent[0]
            ys = cap.center.y + distances[:, None] * outward[1] + along * tangent[1]
            free = _covered(usable, xs, ys)
            hits = (_covered(faint, xs, ys) & free).sum(axis=1)
            support = np.where(free.mean(axis=1) >= BODY.side_min_free, hits / np.maximum(free.sum(axis=1), 1), 0)
            step = _side_steps(images.brightness_change, xs, ys, outward, free)
            sides.append(
                [
                    (float(d), float(s))
                    for d, s, sharpness in zip(distances, support, step)
                    if s >= BODY.side_min_support and sharpness >= BODY.side_min_step
                ]
            )

        def pairs(
            near: list[tuple[float, float]], far: list[tuple[float, float]]
        ) -> list[tuple[float, float, float]]:
            return [
                (a, b, sa + sb)
                for (a, sa), (b, sb) in itertools.product(near, far)
                if smallest <= a + b <= largest
            ]

        for (l, r, sx), (t, b, sy) in itertools.product(pairs(*sides[:2]), pairs(*sides[2:])):
            width, height = l + r, t + b
            support = (sx + sy) / 4
            if best is not None and support <= best[0]:
                continue
            if np.hypot(r - l, b - t) / 2 > max_offset or max(width, height) > BODY.max_aspect * min(width, height):
                continue
            corners = np.array(
                [cap.center.as_tuple + x * right + y * down for x, y in ((-l, -t), (r, -t), (r, b), (-l, b))]
            )
            best = (support, corners, (width, height), angle)

    if best is None:
        return None
    support, corners, size, angle = best
    cx, cy = corners.mean(axis=0)
    return DetectedShape(
        "square", Coordinate(float(cx), float(cy)), corners.round().astype(np.int32), support, Coordinate(*size), float(angle), cap
    )


def find_shape(images: AlignmentImages, config: UvcCamConfig) -> DetectedShape | None:
    """Return the item outline: a circle, or the square body around it if there is one; else a rectangle, else None."""
    min_radius = min_shape_radius_px(config)
    circle = find_circle(images, min_radius)
    if circle is None:
        return find_rectangle(images, min_radius)
    return find_body(images, circle) or circle


def overlay(images: AlignmentImages, shape: DetectedShape | None) -> np.ndarray:
    """The input with the detected shape outlined in green, its cap (if any) in cyan, and a red dot at its centroid."""
    painted = images.input.copy() if images.input.ndim == 3 else cv2.cvtColor(images.input, cv2.COLOR_GRAY2BGR)
    if shape is not None:
        if shape.cap is not None:
            cv2.polylines(painted, [shape.cap.outline], True, STYLE.cap_color, 1)
        cv2.polylines(painted, [shape.outline], True, STYLE.shape_color, 2)
        cv2.circle(painted, (round(shape.center.x), round(shape.center.y)), 5, STYLE.centroid_color, -1)
    return painted


@dataclass(frozen=True)
class ShapeMeasurement:
    # Sides of the shape's (rotated) bounding box: width is the side running more left to
    # right in the image, length the one running more front to back. For a circle both are
    # the diameter, measured along each direction.
    width_mm: float
    length_mm: float
    centroid_px: Coordinate
    # Left-right distance from the baseplate centerline to the centroid; positive when the
    # centroid is right of the centerline in the image, negative when left.
    centerline_delta_mm: float
    # Left-right distance between the shape's leftmost and rightmost points: the diameter of
    # a circle, or the full extent of a rectangle including its rotation.
    total_x_width_mm: float
    # Front-back distance from the shape's point closest to the top of the image to the
    # bottom side of the calibrated baseplate rectangle.
    top_to_baseplate_bottom_mm: float


def _half_extents_px(shape: DetectedShape) -> tuple[float, float]:
    """Return how far ``shape`` reaches from its center, left-right and up-down in the image."""
    across, along = shape.size_px.as_tuple
    if shape.kind == "circle":
        return across / 2, along / 2
    angle = np.deg2rad(shape.angle_deg)
    cos, sin = abs(float(np.cos(angle))), abs(float(np.sin(angle)))
    return (across * cos + along * sin) / 2, (across * sin + along * cos) / 2


def measure_shape(shape: DetectedShape, config: UvcCamConfig) -> ShapeMeasurement:
    """Return the size and position of ``shape`` in mm, at the scale of the baseplate.

    The top of a tall item is closer to the camera than the baseplate, so it
    measures larger than it is. Raises ``ValueError`` when the camera is not calibrated.
    """
    measured = config.calibration_config.measured
    if measured is None:
        raise ValueError("the camera is not calibrated")
    scale = config.calibration_config.mm_per_px
    across, along = shape.size_px.as_tuple
    angle = np.deg2rad(shape.angle_deg)
    half_x, half_y = _half_extents_px(shape)
    return ShapeMeasurement(
        # The scales differ by direction, so a rotated side is converted by its components.
        width_mm=float(np.hypot(across * np.cos(angle) * scale.x, across * np.sin(angle) * scale.y)),
        length_mm=float(np.hypot(along * np.sin(angle) * scale.x, along * np.cos(angle) * scale.y)),
        centroid_px=shape.center,
        centerline_delta_mm=(shape.center.x - measured.centerline_px) * scale.x,
        total_x_width_mm=2 * half_x * scale.x,
        top_to_baseplate_bottom_mm=(measured.base_origin_px.y - (shape.center.y - half_y)) * scale.y,
    )


def _put_label(image: np.ndarray, text: str, x: float, y: float) -> None:
    """Write ``text`` with its left end at (x, y), kept inside the image and readable on any background."""
    (width, height), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, STYLE.label_scale, 1)
    origin = (
        int(np.clip(x, 2, max(image.shape[1] - width - 2, 2))),
        int(np.clip(y, height + 2, image.shape[0] - 4)),
    )
    for color, thickness in (((0, 0, 0), 3), (STYLE.label_color, 1)):
        cv2.putText(image, text, origin, cv2.FONT_HERSHEY_SIMPLEX, STYLE.label_scale, color, thickness, cv2.LINE_AA)


def draw_baseplate(image: np.ndarray, config: UvcCamConfig) -> np.ndarray:
    """Return a copy of ``image`` with the calibrated baseplate rectangle in red and its centerline in yellow.

    Raises ``ValueError`` when the config has no calibration measurements.
    """
    left, top, right, bottom = _baseplate_bounds(config)
    center = round(config.calibration_config.measured.centerline_px)

    annotated = image.copy() if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    cv2.rectangle(annotated, (left, top), (right, bottom), RECTANGLE_COLOR, 2)
    cv2.line(annotated, (center, top), (center, bottom), CENTER_LINE_COLOR, 2)
    return annotated


def annotate_detection(images: AlignmentImages, shape: DetectedShape | None, config: UvcCamConfig) -> np.ndarray:
    """The input with the calibrated baseplate and, if there is a ``shape``, its outline, centroid and measurements."""
    painted = overlay(replace(images, input=draw_baseplate(images.input, config)), shape)
    if shape is None:
        return painted

    found = measure_shape(shape, config)
    # Beside the baseplate, where the text covers neither the item nor the plate.
    label_x = _baseplate_bounds(config)[2] + 15
    lines = (
        shape.kind,
        f"width {found.width_mm:.1f} mm, length {found.length_mm:.1f} mm",
        f"centroid ({shape.center.x:.1f}, {shape.center.y:.1f}) px",
        f"total x width {found.total_x_width_mm:.1f} mm",
        f"top to baseplate bottom {found.top_to_baseplate_bottom_mm:.1f} mm",
    )
    for line, text in enumerate(lines):
        _put_label(painted, text, label_x, shape.center.y + 28 * (line - 2))
    return painted

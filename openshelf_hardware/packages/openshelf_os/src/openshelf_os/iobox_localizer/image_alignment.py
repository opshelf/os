"""Image alignment experiments for the IO box localizer.

Finds what is new in an input image of the IO box compared with the calibration
image of the empty box (``empty_box.jpg``), while ignoring the lighting changes
an item causes (its reflections in the glossy walls and floor):

1. **Shift check.** Phase correlation measures how far the input has moved
   relative to the calibration image. A shift above ``MAX_SHIFT_PX`` (camera
   bumped) is reported and undone before comparing.
2. **Item area only.** The comparison is limited to the calibrated baseplate
   rectangle from ``vision_config.yaml``, grown by ``MASK_MARGIN_PX``; the side
   walls, where most reflections land, are ignored.
3. **Edges, not brightness.** Broad lighting is removed from both images by
   subtracting a heavily blurred copy (``FLATTEN_SIGMA_PX``), the Sobel edge
   strength of each is computed, and the edge maps are compared. Soft
   reflections have weak edges and mostly cancel; item outlines do not.

The edge difference is thresholded at ``EDGE_THRESHOLD`` (raw edge strength, not
stretched per image, so the threshold means the same in every image).

4. **Item outline.** The binary image is searched for a circle (round bottles,
   caps), then, failing that, a rotated rectangle (square bottles, trays). The
   circle's radius, or half the rectangle's shorter side, must be at least
   ``MIN_SIZE_SCREW_RADII`` times the calibrated screw radius.

Results go to ``processed_images/<input name>/``: ``sobel.png``,
``raw_difference.png`` (plain brightness difference, for comparison),
``edge_difference.png``, ``binary.png`` and ``binary_overlay.png`` (the
detected shape outlined in green with a red dot at its centroid, on the
input), all shown together in one window.

Usage::

    python image_alignment.py bottle_small_center.jpg
    python image_alignment.py tray_full_good.jpg --no-show
"""

from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from openshelf_os.iobox_localizer.calibration import _profile_peaks
from openshelf_os.iobox_localizer.image_processing import (
    TEST_IMAGES_DIR,
    output_dir,
    show,
    sobel_xy,
)
from openshelf_os.iobox_localizer.models import DEFAULT_CONFIG_PATH, UvcCamConfig, load_vision_config

CALIBRATION_IMAGE = "empty_box.jpg"
LABEL_COLOR = (0, 255, 255)  # yellow, BGR

# A measured shift larger than this (in pixels) is reported and corrected.
MAX_SHIFT_PX = 0.5
# Pixels the item-area mask extends beyond the calibrated baseplate rectangle,
# so tall items (which look larger, being closer to the camera) and items at the
# front edge (large bottles, trays overhang it by about 30-40 px) still fit.
MASK_MARGIN_PX = 40
# Sigma of the blur whose subtraction removes broad lighting; larger than the
# finest reflection blobs, smaller than the image.
FLATTEN_SIGMA_PX = 25.0
# Edge-difference strength at or above which a pixel counts as new.
EDGE_THRESHOLD = 40.0
# Calibration-image edge strength at or above which an edge counts as part of
# the empty box (panel sides, handle bar, front edge), and how far (square
# kernel, pixels) those edges are grown. Binary pixels there may be the box
# itself rather than an item, so they cannot propose a rectangle side.
STATIC_EDGE_THRESHOLD = 60.0
STATIC_EDGE_GROW_PX = 7

# Shape detection on the binary image. A circle's radius, or half a rectangle's
# shorter side, must be at least this many times the calibrated screw radius.
MIN_SIZE_SCREW_RADII = 2.0
# Binary pixels are grown by this kernel (pixels) before checking how much of a
# candidate outline they cover, so an outline a pixel or two off still counts.
SUPPORT_GROW_PX = 5
# Least fraction of a circle's outline that must lie on binary pixels. Round
# outlines score 0.98-1.00; square bottles and trays at most about 0.84.
CIRCLE_MIN_SUPPORT = 0.9
# Least fraction of a rectangle's outline (away from static edges) on binary
# pixels, and the least fraction of its outline that must be away from them.
RECTANGLE_MIN_SUPPORT = 0.8
RECTANGLE_MIN_FREE = 0.6
# Rectangles are ranked by covered outline points minus this many times the
# uncovered ones: large enough that a partly covered outline loses to the item,
# small enough that the whole item beats one of its own compartments.
RECTANGLE_MISS_PENALTY = 2.0
# Rotations searched for rectangles, in degrees; 90 degrees covers every rotation.
RECTANGLE_ANGLES_DEG = tuple(range(-44, 46, 2))
# Candidate sides per axis and rotation, and the least spacing between them.
RECTANGLE_SIDES_PER_AXIS = 10
RECTANGLE_SIDE_SEPARATION_PX = 6
SHAPE_COLOR = (0, 255, 0)  # green, BGR
CENTROID_COLOR = (0, 0, 255)  # red, BGR


@dataclass(frozen=True)
class Shift:
    dx: float
    dy: float
    # Phase correlation peak strength, 0-1: how confident the estimate is.
    response: float

    @property
    def magnitude(self) -> float:
        return float(np.hypot(self.dx, self.dy))


@dataclass(frozen=True)
class AlignmentImages:
    # The input as compared: shifted back onto the calibration image if it had moved.
    input: np.ndarray
    shift: Shift
    shift_corrected: bool
    # Sobel gradient magnitude of the input, 8-bit grayscale, for reference.
    input_sobel: np.ndarray
    # Plain absolute brightness difference from the calibration image, for comparison.
    raw_difference: np.ndarray
    # Item area: 255 inside, 0 outside.
    mask: np.ndarray
    # |edges(input) - edges(calibration)| after lighting removal, inside the mask; float32.
    edge_difference: np.ndarray
    # The edge difference thresholded: 255 at or above the threshold, 0 elsewhere.
    binary: np.ndarray
    # Strong edges of the calibration image itself (the empty box), grown: 255 on them.
    static_edges: np.ndarray


def _gray(image: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image


def measure_shift(reference: np.ndarray, image: np.ndarray) -> Shift:
    """Return how far ``image`` has moved relative to ``reference``, by phase correlation.

    A Hanning window tapers the borders so the image edges do not dominate.
    Positive ``dx``/``dy`` mean the content moved right/down.
    """
    ref = _gray(reference).astype(np.float32)
    img = _gray(image).astype(np.float32)
    window = cv2.createHanningWindow((ref.shape[1], ref.shape[0]), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(ref, img, window)
    return Shift(float(dx), float(dy), float(response))


def undo_shift(image: np.ndarray, shift: Shift) -> np.ndarray:
    """Return ``image`` moved back by ``shift`` so it lines up with the reference."""
    matrix = np.float32([[1, 0, -shift.dx], [0, 1, -shift.dy]])
    return cv2.warpAffine(image, matrix, (image.shape[1], image.shape[0]), borderMode=cv2.BORDER_REPLICATE)


def item_area_mask(shape: tuple[int, ...], config: UvcCamConfig, margin_px: int = MASK_MARGIN_PX) -> np.ndarray:
    """Return the item-area mask: the calibrated baseplate rectangle grown by ``margin_px``.

    Raises ``ValueError`` when the config has no calibration measurements.
    """
    measured = config.calibration_config.measured
    if config.calibration_config.is_calibrated is False or measured is None:
        raise ValueError("the vision config is not calibrated; run image_processing.py first")

    height, width = shape[:2]
    left = round(measured.base_origin_px.x) - margin_px
    bottom = round(measured.base_origin_px.y) + margin_px
    right = round(measured.base_origin_px.x + measured.base_size_px.x) + margin_px
    top = round(measured.base_origin_px.y - measured.base_size_px.y) - margin_px

    mask = np.zeros((height, width), np.uint8)
    mask[max(top, 0) : min(bottom, height), max(left, 0) : min(right, width)] = 255
    return mask


def lighting_free_edges(image: np.ndarray, sigma_px: float = FLATTEN_SIGMA_PX, ksize: int = 3) -> np.ndarray:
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
    max_shift_px: float = MAX_SHIFT_PX,
    margin_px: int = MASK_MARGIN_PX,
    sigma_px: float = FLATTEN_SIGMA_PX,
    threshold: float = EDGE_THRESHOLD,
) -> AlignmentImages:
    """Return what is new in ``image`` compared with ``calibration``, ignoring lighting changes.

    Checks for a shift first (and undoes it when larger than ``max_shift_px``),
    then compares lighting-free edge maps of the two images inside the item area
    and thresholds the difference. Both images must have the same size.
    """
    if image.shape[:2] != calibration.shape[:2]:
        raise ValueError(
            f"image size {image.shape[1]}x{image.shape[0]} does not match "
            f"calibration size {calibration.shape[1]}x{calibration.shape[0]}"
        )

    shift = measure_shift(calibration, image)
    corrected = shift.magnitude > max_shift_px
    if corrected:
        image = undo_shift(image, shift)

    mask = item_area_mask(image.shape, config, margin_px)
    calibration_edges = lighting_free_edges(calibration, sigma_px, ksize)
    edge_difference = np.abs(lighting_free_edges(image, sigma_px, ksize) - calibration_edges)
    edge_difference[mask == 0] = 0
    binary = np.where(edge_difference >= threshold, 255, 0).astype(np.uint8)
    static_edges = cv2.dilate(
        np.where(calibration_edges >= STATIC_EDGE_THRESHOLD, 255, 0).astype(np.uint8),
        np.ones((STATIC_EDGE_GROW_PX, STATIC_EDGE_GROW_PX), np.uint8),
    )

    return AlignmentImages(
        input=image,
        shift=shift,
        shift_corrected=corrected,
        input_sobel=sobel_xy(image, ksize=ksize),
        raw_difference=cv2.absdiff(_gray(image), _gray(calibration)),
        mask=mask,
        edge_difference=edge_difference,
        binary=binary,
        static_edges=static_edges,
    )


@dataclass(frozen=True)
class DetectedShape:
    kind: str  # "circle" or "rectangle"
    # Centroid in image pixels.
    center: tuple[float, float]
    # Closed outline in image pixels, for cv2.polylines.
    outline: np.ndarray
    # Fraction of the outline covered by binary pixels.
    support: float
    # Circle: (radius, radius). Rectangle: (width, height) before rotation.
    size_px: tuple[float, float]
    # Rectangle rotation in degrees (counterclockwise on screen); 0 for a circle.
    angle_deg: float = 0.0


def min_shape_radius_px(config: UvcCamConfig) -> float:
    """Return the smallest circle radius (or half rectangle side) worth detecting.

    Raises ``ValueError`` when the config predates the screw-radius measurement.
    """
    measured = config.calibration_config.measured
    if measured is None or measured.screw_radius_px is None:
        raise ValueError("the vision config has no screw radius; run image_processing.py --recalibrate")
    return MIN_SIZE_SCREW_RADII * measured.screw_radius_px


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

    grown = cv2.dilate(images.binary, np.ones((SUPPORT_GROW_PX, SUPPORT_GROW_PX), np.uint8))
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
    return DetectedShape("circle", (px, py), outline, support, (r, r))


def _side_points(left: int, top: int, right: int, bottom: int, step: int = 3) -> tuple[np.ndarray, np.ndarray]:
    xs = np.arange(left, right + 1, step)
    ys = np.arange(top, bottom + 1, step)
    return (
        np.concatenate([xs, xs, np.full_like(ys, left), np.full_like(ys, right)]),
        np.concatenate([np.full_like(xs, top), np.full_like(xs, bottom), ys, ys]),
    )


def _profile_sides(profile: np.ndarray, count: int = RECTANGLE_SIDES_PER_AXIS) -> list[int]:
    return [i for i in _profile_peaks(profile, count, RECTANGLE_SIDE_SEPARATION_PX) if profile[i] > 0]


def find_rectangle(
    images: AlignmentImages,
    min_half_side_px: float,
    *,
    min_support: float = RECTANGLE_MIN_SUPPORT,
    angles_deg: tuple[int, ...] = RECTANGLE_ANGLES_DEG,
) -> DetectedShape | None:
    """Return the best-covered rotated rectangle in the binary image inside the item area, or None.

    For each rotation the binary is turned so a rectangle at that angle is
    axis-aligned; rows and columns holding the most binary pixels away from the
    empty box's own edges (plus the most binary pixels overall, for sides that
    run along a box edge) become candidate sides. Every pair of rows with every
    pair of columns is scored on the sample points of its outline that are away
    from box edges: the fraction on binary pixels must reach ``min_support``,
    and among those the outline with the most covered points, less
    ``RECTANGLE_MISS_PENALTY`` per uncovered one, wins.
    """
    x, y, w, h = cv2.boundingRect(images.mask)
    pad = max(w, h) // 4  # room for the corners when rotated
    def padded(image: np.ndarray) -> np.ndarray:
        return cv2.copyMakeBorder(image[y : y + h, x : x + w], pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    binary, static = padded(images.binary), padded(images.static_edges)
    size = (binary.shape[1], binary.shape[0])
    center = (size[0] / 2, size[1] / 2)
    kernel = np.ones((SUPPORT_GROW_PX, SUPPORT_GROW_PX), np.uint8)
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
                if away.mean() < RECTANGLE_MIN_FREE:
                    continue
                hits = grown[ys, xs][away] > 0
                support = float(hits.mean())
                score = float(hits.sum()) - RECTANGLE_MISS_PENALTY * float((~hits).sum())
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
        (float(cx), float(cy)),
        outline.round().astype(np.int32),
        support,
        (float(right - left), float(bottom - top)),
        float(angle),
    )


def find_shape(images: AlignmentImages, config: UvcCamConfig) -> DetectedShape | None:
    """Return the item outline in the binary image: a circle if one is found, else a rectangle, else None."""
    min_radius = min_shape_radius_px(config)
    return find_circle(images, min_radius) or find_rectangle(images, min_radius)


def to_display(values: np.ndarray, threshold: float = EDGE_THRESHOLD) -> np.ndarray:
    """Scale a float edge-difference map to 8 bits for viewing; the threshold lands at 128."""
    return np.clip(values * (128.0 / threshold), 0, 255).astype(np.uint8)


def overlay(images: AlignmentImages, shape: DetectedShape | None) -> np.ndarray:
    """The input with only the detected shape outlined in green and a red dot at its centroid."""
    painted = images.input.copy() if images.input.ndim == 3 else cv2.cvtColor(images.input, cv2.COLOR_GRAY2BGR)
    if shape is not None:
        cv2.polylines(painted, [shape.outline], True, SHAPE_COLOR, 2)
        cv2.circle(painted, (round(shape.center[0]), round(shape.center[1])), 5, CENTROID_COLOR, -1)
    return painted


def _labeled(image: np.ndarray, label: str) -> np.ndarray:
    tile = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR) if image.ndim == 2 else image.copy()
    cv2.putText(tile, label, (12, 32), cv2.FONT_HERSHEY_SIMPLEX, 1.0, LABEL_COLOR, 2)
    return tile


def grid(images: AlignmentImages, shape: DetectedShape | None, threshold: float = EDGE_THRESHOLD) -> np.ndarray:
    """All images in a labeled 3x2 grid.

    Input and its Sobel; raw brightness difference and the lighting-free edge
    difference; the binary image and the shape detected in it, on the input.
    """
    shape_label = f"{shape.kind} on input" if shape is not None else "no shape found"
    rows = [
        (_labeled(images.input, "input"), _labeled(images.input_sobel, "input sobel")),
        (
            _labeled(images.raw_difference, "raw difference"),
            _labeled(to_display(images.edge_difference, threshold), "edge difference (item area)"),
        ),
        (_labeled(images.binary, f"binary >= {threshold:g}"), _labeled(overlay(images, shape), shape_label)),
    ]
    return np.vstack([np.hstack(row) for row in rows])


def _read(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise FileNotFoundError(f"could not read {path}")
    return image


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("image", help="input image file name inside test_images/")
    parser.add_argument(
        "--calibration-image",
        default=CALIBRATION_IMAGE,
        help="empty-box image inside test_images/ to compare against",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="calibrated vision config YAML that provides the item area",
    )
    parser.add_argument("--ksize", type=int, default=3, choices=(1, 3, 5, 7), help="Sobel kernel size")
    parser.add_argument("--no-show", action="store_true", help="save only, do not open a window")
    args = parser.parse_args()

    source = TEST_IMAGES_DIR / args.image
    try:
        config = load_vision_config(args.config)
        images = compare_to_calibration(
            _read(source),
            _read(TEST_IMAGES_DIR / args.calibration_image),
            config,
            ksize=args.ksize,
        )
        shape = find_shape(images, config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    shift = images.shift
    status = "corrected" if images.shift_corrected else f"within {MAX_SHIFT_PX} px, not corrected"
    print(f"shift ({shift.dx:+.2f}, {shift.dy:+.2f}) px, response {shift.response:.2f}: {status}")

    directory = output_dir(source)
    outputs = {
        "sobel": images.input_sobel,
        "raw_difference": images.raw_difference,
        "edge_difference": to_display(images.edge_difference),
        "binary": images.binary,
        "binary_overlay": overlay(images, shape),
    }
    for name, image in outputs.items():
        path = directory / f"{name}.png"
        cv2.imwrite(str(path), image)
        print(path)

    white = int(np.count_nonzero(images.binary))
    print(f"edge threshold {EDGE_THRESHOLD:g}: {white} pixels ({100 * white / images.binary.size:.3f}%)")

    if shape is None:
        print("shape: none found")
    elif shape.kind == "circle":
        print(
            f"shape: circle, center ({shape.center[0]:.1f}, {shape.center[1]:.1f}), "
            f"radius {shape.size_px[0]:.1f} px, support {shape.support:.2f}"
        )
    else:
        print(
            f"shape: rectangle, center ({shape.center[0]:.1f}, {shape.center[1]:.1f}), "
            f"{shape.size_px[0]:.0f} x {shape.size_px[1]:.0f} px at {shape.angle_deg:+.0f} deg, "
            f"support {shape.support:.2f}"
        )

    if args.no_show is False:
        show(f"{source.name} vs {args.calibration_image} (press any key)", grid(images, shape))

    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Camera calibration for the IO box localizer.

:func:`calibrate` measures the baseplate in an image of the empty IO box:

1. The strongest axis-aligned rectangles in the Sobel edges are candidates for the
   baseplate. Their left and right sides are reliable. Their top and bottom are not:
   the LED strip and the light under the door make edges just outside the plate.
2. Each of the four screws is searched for where it should be in a candidate. Its
   center is the point the whole screw is most concentric around, so glare or a
   single ring of the screw cannot pull it aside. The first candidate with all four
   screws, at right angles to each other, is the baseplate.
3. The plate's back and front edges are then looked for close to where the screws
   say they are.

The baseplate is drawn in red with a yellow line midway between its left and right
sides, the screws and vertical lines in green, and the horizontal lines in purple.
The measured pixel values (screw pitch and radius, baseplate origin and size,
centerline) go into the config's ``calibration_config.measured`` section, which is
then marked calibrated. :func:`calibrate_frames` does the same from several frames
of one scene, and refuses when they disagree.

This module reads and writes no files; ``image_processing.py`` is the script
that loads the config and image, calls :func:`calibrate`, and saves the results.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, replace

import cv2
import numpy as np

from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig, UvcCamConfig
from openshelf_os.utils.coordinate import Coordinate

# Drawing colors, in OpenCV's BGR order.
RECTANGLE_COLOR = (0, 0, 255)  # red
CENTER_LINE_COLOR = (0, 255, 255)  # yellow
CIRCLE_COLOR = (0, 255, 0)  # green: the four circles and their vertical connecting lines
HORIZONTAL_LINK_COLOR = (255, 0, 160)  # purple: their horizontal connecting lines

# Baseplate layout, measured in photos of the IO box (not taken from a drawing).
# Fractions of the plate's width in the image:
SCREW_OFFSET_X = 0.166  # each screw column, from the centerline
FRONT_SCREWS_Y = 0.160  # front screw row, from the candidate rectangle's bottom side
SCREW_PITCH_Y = 0.841  # between the front and back screw rows
SCREW_SEARCH = 0.058  # how far from its expected position a screw is searched for
SCREW_EXTENT = 0.035  # radius around a screw's center that covers the whole screw
# Fractions of the distance between the front and back screw rows in the image:
BACK_EDGE_Y = 0.184  # plate's back edge, from the back screw row
FRONT_EDGE_Y = 0.169  # plate's front edge, from the front screw row
# Under the 6 px (0.027) to the nearest wrong edge, the lip behind the plate.
EDGE_SEARCH = 0.018

# How much of the brightness variation around a screw must be rings around its center.
# Visible screws score 0.5 or more in the test photos, and covered ones under 0.4.
MIN_CONCENTRICITY = 0.45
MIN_SCREW_CONTRAST = 8.0  # grey levels; noise on a bare plate can look concentric
MAX_SCREW_ANGLE_ERROR_DEG = 2.0
# A plate edge must change brightness by at least this fraction of the plate's brightness.
MIN_EDGE_STEP = 0.1
# Rectangles tried, strongest first, before giving up.
MAX_RECTANGLES = 40
# Largest difference between frames of one scene, for any screw center or plate edge.
MAX_FRAME_SPREAD_PX = 2.0


@dataclass(frozen=True)
class Rectangle:
    left: int
    top: int
    right: int
    bottom: int
    score: float
    # Mean edge strength along each side: left, top, right, bottom.
    side_scores: tuple[float, float, float, float]

    @property
    def center_x(self) -> float:
        """X position midway between the left and right sides."""
        return (self.left + self.right) / 2


def _profile_peaks(profile: np.ndarray, count: int, min_separation: int) -> list[int]:
    """Indices of the ``count`` highest values of ``profile``, at least ``min_separation`` apart."""
    peaks: list[int] = []
    for index in np.argsort(profile)[::-1]:
        if all(abs(int(index) - peak) >= min_separation for peak in peaks):
            peaks.append(int(index))
        if len(peaks) == count:
            break
    return peaks


def _edge_gradients(image: np.ndarray, ksize: int) -> tuple[np.ndarray, np.ndarray]:
    """Absolute Sobel X and Y gradients of the lightly blurred grayscale image.

    The X gradient responds to vertical lines and the Y gradient to horizontal ones.
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    gray = cv2.GaussianBlur(gray, (5, 5), 0).astype(np.float64)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=ksize))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=ksize))
    return gx, gy


def _search_bounds(
    shape: tuple[int, ...], search: tuple[float, float, float, float]
) -> tuple[int, int, int, int]:
    """Pixel bounds (x0, y0, x1, y1) of a search window given as frame fractions."""
    height, width = shape[:2]
    return (
        int(search[0] * width),
        int(search[1] * height),
        int(search[2] * width),
        int(search[3] * height),
    )


def find_rectangles(
    image: np.ndarray,
    *,
    ksize: int = 3,
    search: tuple[float, float, float, float] = (0.25, 0.15, 0.75, 0.85),
    candidates_per_axis: int = 10,
    min_separation_px: int = 10,
    min_size_frac: float = 0.08,
    band_px: int = 2,
) -> list[Rectangle]:
    """Return axis-aligned rectangles in ``image``, strongest first.

    Vertical sides are looked for in the X gradient and horizontal sides in the Y
    gradient. Within the ``search`` window (left, top, right, bottom as fractions
    of the frame), the columns and rows with the most edge energy become
    candidate sides; every left/right and top/bottom pair at least
    ``min_size_frac`` of the frame apart is a candidate rectangle.

    A rectangle's score is the mean of its four side scores, where a side scores
    the mean edge strength along that side only (within ``band_px`` of it, to
    allow for slight tilt). Averaging over the side, not requiring every pixel,
    keeps a partly covered side from ruling a rectangle out.
    """
    gx, gy = _edge_gradients(image, ksize)
    height, width = gx.shape
    x0, y0, x1, y1 = _search_bounds(gx.shape, search)

    # Widen each gradient by the band so a side scores its best nearby line.
    kernel = np.ones((2 * band_px + 1, 2 * band_px + 1), np.uint8)
    gx_band = cv2.dilate(gx, kernel)
    gy_band = cv2.dilate(gy, kernel)

    columns = [x0 + c for c in _profile_peaks(gx[y0:y1, x0:x1].mean(axis=0), candidates_per_axis, min_separation_px)]
    rows = [y0 + r for r in _profile_peaks(gy[y0:y1, x0:x1].mean(axis=1), candidates_per_axis, min_separation_px)]

    min_width, min_height = min_size_frac * width, min_size_frac * height
    rectangles: list[Rectangle] = []
    for left, right in itertools.combinations(sorted(columns), 2):
        if right - left < min_width:
            continue
        for top, bottom in itertools.combinations(sorted(rows), 2):
            if bottom - top < min_height:
                continue
            sides = (
                float(gx_band[top:bottom + 1, left].mean()),
                float(gy_band[top, left:right + 1].mean()),
                float(gx_band[top:bottom + 1, right].mean()),
                float(gy_band[bottom, left:right + 1].mean()),
            )
            rectangles.append(Rectangle(left, top, right, bottom, sum(sides) / 4, sides))

    rectangles.sort(key=lambda rectangle: rectangle.score, reverse=True)
    return rectangles


@dataclass(frozen=True)
class Circle:
    x: float
    y: float
    radius: float


@dataclass(frozen=True)
class CircleQuad:
    # Corners in order around the quadrilateral, so consecutive corners are linked.
    corners: tuple[Circle, Circle, Circle, Circle]
    # Largest deviation of a corner angle from 90 degrees.
    angle_error_deg: float

    def links(self) -> list[tuple[Circle, Circle]]:
        """The four connecting lines, each as a pair of consecutive corners."""
        return [(self.corners[i], self.corners[(i + 1) % 4]) for i in range(4)]

    def pitch_px(self) -> tuple[float, float]:
        """Mean length of the horizontal links and of the vertical links, in pixels."""
        horizontal: list[float] = []
        vertical: list[float] = []
        for start, end in self.links():
            length = float(np.hypot(end.x - start.x, end.y - start.y))
            (vertical if _is_vertical(start, end) else horizontal).append(length)
        return float(np.mean(horizontal)), float(np.mean(vertical))


def _is_vertical(start: Circle, end: Circle) -> bool:
    return abs(end.y - start.y) > abs(end.x - start.x)


def _corner_angle_deg(previous: Circle, corner: Circle, following: Circle) -> float:
    a = np.array([previous.x - corner.x, previous.y - corner.y])
    b = np.array([following.x - corner.x, following.y - corner.y])
    cosine = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    return float(np.degrees(np.arccos(np.clip(cosine, -1.0, 1.0))))


def _ring_profiles(
    gray: np.ndarray, xs: np.ndarray, ys: np.ndarray, extent: float, rings: int = 17, angles: int = 24
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Describe how ring-like ``gray`` is around each of the points (xs, ys).

    Returns, per point, the concentricity (the share of the brightness variation
    within ``extent`` that is between rings instead of along them, 0 to 1), the
    contrast between rings in grey levels, and the mean brightness of each ring.
    """
    radii = np.linspace(0, extent, rings)
    theta = np.linspace(0, 2 * np.pi, angles, endpoint=False)
    map_x = (xs[:, None] + np.outer(radii, np.cos(theta)).ravel()).astype(np.float32)
    map_y = (ys[:, None] + np.outer(radii, np.sin(theta)).ravel()).astype(np.float32)
    samples = cv2.remap(gray, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    samples = samples.reshape(len(xs), rings, angles)

    weights = radii / radii.sum()  # a ring counts for its area
    profiles = samples.mean(axis=2)
    mean = (profiles * weights).sum(axis=1, keepdims=True)
    between = (weights * (profiles - mean) ** 2).sum(axis=1)
    within = (weights * samples.var(axis=2)).sum(axis=1)
    # The constant keeps noise on a featureless patch from scoring.
    return between / (between + within + 25.0), np.sqrt(between), profiles


def _outer_radius(profile: np.ndarray, extent: float) -> float:
    """Return the radius of a screw's outermost clear edge, from its ring brightness."""
    slope = np.abs(np.diff(profile))
    clear = np.flatnonzero(slope >= 0.4 * slope.max())
    return float((clear[-1] + 0.5) * extent / (len(profile) - 1))


def find_screw(gray: np.ndarray, x: float, y: float, search_px: float, extent: float) -> Circle | None:
    """Return the screw within ``search_px`` of (x, y), or None when there is none to see.

    ``extent`` is a radius that covers the whole screw.
    """
    for reach, step in ((search_px, 1.0), (1.0, 0.25)):
        offsets = np.arange(-reach, reach + step / 2, step)
        grid_x, grid_y = np.meshgrid(x + offsets, y + offsets)
        xs, ys = grid_x.ravel(), grid_y.ravel()
        concentricity, contrast, profiles = _ring_profiles(gray, xs, ys, extent)
        best = int(np.argmax(concentricity))
        x, y = float(xs[best]), float(ys[best])

    if concentricity[best] < MIN_CONCENTRICITY or contrast[best] < MIN_SCREW_CONTRAST:
        return None
    return Circle(x, y, _outer_radius(profiles[best], extent))


def find_screws(gray: np.ndarray, rectangle: Rectangle) -> CircleQuad | None:
    """Return the four screws of the baseplate ``rectangle``, or None if they are not all there.

    The corners are back left, back right, front right, front left.
    """
    width = rectangle.right - rectangle.left
    left = rectangle.center_x - SCREW_OFFSET_X * width
    right = rectangle.center_x + SCREW_OFFSET_X * width
    front = rectangle.bottom - FRONT_SCREWS_Y * width
    back = front - SCREW_PITCH_Y * width

    screws: list[Circle] = []
    for x, y in ((left, back), (right, back), (right, front), (left, front)):
        screw = find_screw(gray, x, y, SCREW_SEARCH * width, SCREW_EXTENT * width)
        if screw is None:
            return None
        screws.append(screw)

    error = max(
        abs(90.0 - _corner_angle_deg(screws[i - 1], screws[i], screws[(i + 1) % 4])) for i in range(4)
    )
    if error > MAX_SCREW_ANGLE_ERROR_DEG:
        return None
    return CircleQuad((screws[0], screws[1], screws[2], screws[3]), error)


def find_plate_edges(gray: np.ndarray, rectangle: Rectangle, screws: CircleQuad) -> tuple[int, int] | None:
    """Return the first and last image row of the baseplate, or None when an edge is not visible.

    Each edge is the largest step between the bright plate and the dark gap next to
    it, close to where the screws place it.
    """
    back_left, back_right, front_right, front_left = screws.corners
    back = (back_left.y + back_right.y) / 2
    front = (front_left.y + front_right.y) / 2
    pitch = front - back

    # The median over the width ignores reflections and anything else that is local.
    rows = np.median(gray[:, rectangle.left + 5 : rectangle.right - 4], axis=1)
    min_step = MIN_EDGE_STEP * float(np.median(rows[round(back) : round(front)]))
    brighter = np.diff(rows)  # brighter[y] is the step from row y to row y + 1

    def largest_step(steps: np.ndarray, expected: float) -> int | None:
        first = max(round(expected - EDGE_SEARCH * pitch), 0)
        last = min(round(expected + EDGE_SEARCH * pitch), len(steps) - 1)
        if first > last:
            return None
        row = first + int(np.argmax(steps[first : last + 1]))
        return row if steps[row] >= min_step else None

    # The plate starts one row after its step up, and ends on the row before its step down.
    before_top = largest_step(brighter, back - BACK_EDGE_Y * pitch - 1)
    bottom = largest_step(-brighter, front + FRONT_EDGE_Y * pitch)
    if before_top is None or bottom is None:
        return None
    return before_top + 1, bottom


def draw_circle_quad(image: np.ndarray, quad: CircleQuad) -> np.ndarray:
    """Return a copy of ``image`` with the four circles and vertical links in green, horizontal links in purple."""
    annotated = image.copy() if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    for start, end in quad.links():
        color = CIRCLE_COLOR if _is_vertical(start, end) else HORIZONTAL_LINK_COLOR
        cv2.line(annotated, (round(start.x), round(start.y)), (round(end.x), round(end.y)), color, 2)
    for circle in quad.corners:
        cv2.circle(annotated, (round(circle.x), round(circle.y)), max(round(circle.radius), 4) + 2, CIRCLE_COLOR, 2)
    return annotated


def draw_rectangle(image: np.ndarray, rectangle: Rectangle) -> np.ndarray:
    """Return a copy of ``image`` with ``rectangle`` in red and its vertical center line in yellow."""
    annotated = image.copy() if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    cv2.rectangle(annotated, (rectangle.left, rectangle.top), (rectangle.right, rectangle.bottom), RECTANGLE_COLOR, 2)
    center = round(rectangle.center_x)
    cv2.line(annotated, (center, rectangle.top), (center, rectangle.bottom), CENTER_LINE_COLOR, 2)
    cv2.putText(
        annotated,
        f"center x {rectangle.center_x:.1f}",
        (rectangle.left + 4, rectangle.top - 8),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        CENTER_LINE_COLOR,
        2,
    )
    return annotated


@dataclass(frozen=True)
class Detection:
    """The baseplate and screws found in one image, or agreed on by several."""

    rectangle: Rectangle
    screws: CircleQuad

    def positions(self) -> list[float]:
        """Every measured position: the plate's four sides, then each screw's center."""
        plate = self.rectangle
        sides = [float(plate.left), float(plate.top), float(plate.right), float(plate.bottom)]
        return sides + [value for screw in self.screws.corners for value in (screw.x, screw.y)]

    def measured(self) -> CalibrationConfig.Measured:
        """Return the values the config stores."""
        plate = self.rectangle
        pitch_x, pitch_y = self.screws.pitch_px()
        return CalibrationConfig.Measured(
            screw_pitch_px=Coordinate(x=pitch_x, y=pitch_y),
            base_origin_px=Coordinate(x=plate.left, y=plate.bottom),
            base_size_px=Coordinate(x=plate.right - plate.left, y=plate.bottom - plate.top),
            centerline_px=plate.center_x,
            screw_radius_px=float(np.mean([screw.radius for screw in self.screws.corners])),
        )


@dataclass(frozen=True)
class CalibrationResult:
    # The input image with what was found drawn on it, for inspection.
    annotated: np.ndarray
    # The values written into the config; None when calibration failed.
    measured: CalibrationConfig.Measured | None
    # Why calibration failed; None when it succeeded.
    failure: str | None = None
    # True when it failed because frames of one scene gave different results.
    inconsistent: bool = False

    @property
    def succeeded(self) -> bool:
        return self.measured is not None


def _detect(image: np.ndarray, ksize: int) -> tuple[Detection | None, Rectangle | None, str | None]:
    """Return the baseplate in ``image``, or else the best rectangle (if any) and what was not found."""
    rectangles = find_rectangles(image, ksize=ksize)
    if not rectangles:
        return None, None, "no baseplate rectangle found"

    gray = (cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image).astype(np.float32)
    tried: set[tuple[int, int, int]] = set()
    for rectangle in rectangles[:MAX_RECTANGLES]:
        # The top side plays no part in the search, so candidates that differ only there are repeats.
        key = (rectangle.left, rectangle.right, rectangle.bottom)
        if key in tried:
            continue
        tried.add(key)
        screws = find_screws(gray, rectangle)
        if screws is None:
            continue
        edges = find_plate_edges(gray, rectangle, screws)
        if edges is None:
            return None, rectangle, "the baseplate's back or front edge is not where its screws place it"
        top, bottom = edges
        return Detection(replace(rectangle, top=top, bottom=bottom), screws), None, None

    return None, rectangles[0], "no four screws with right-angled connecting lines"


def _draw_detection(image: np.ndarray, detection: Detection) -> np.ndarray:
    return draw_circle_quad(draw_rectangle(image, detection.rectangle), detection.screws)


def _combine(detections: list[Detection]) -> Detection:
    """Return the median of every measurement in ``detections``."""
    left, top, right, bottom, *centers = np.median([found.positions() for found in detections], axis=0)
    radii = np.median([[screw.radius for screw in found.screws.corners] for found in detections], axis=0)
    back_left, back_right, front_right, front_left = (
        Circle(float(centers[2 * i]), float(centers[2 * i + 1]), float(radii[i])) for i in range(4)
    )
    first = detections[0]
    return Detection(
        replace(first.rectangle, left=round(left), top=round(top), right=round(right), bottom=round(bottom)),
        replace(first.screws, corners=(back_left, back_right, front_right, front_left)),
    )


def calibrate_frames(images: Sequence[np.ndarray], config: UvcCamConfig, *, ksize: int = 3) -> CalibrationResult:
    """Measure the baseplate in several frames of the same scene and record it in ``config``.

    Every frame must show the baseplate and all must agree within
    ``MAX_FRAME_SPREAD_PX``; the recorded values are the medians. On success,
    ``config.calibration_config.measured`` is set and the config is marked
    calibrated; saving it is up to the caller. On failure the config is left
    unchanged and the result's ``failure`` says what went wrong. Either way the
    result carries an annotated copy of one frame showing what was found.
    Raises ``ValueError`` when ``images`` is empty.
    """
    if len(images) == 0:
        raise ValueError("calibration needs at least one image")

    detections: list[Detection] = []
    failed: CalibrationResult | None = None
    for image in images:
        detection, rectangle, failure = _detect(image, ksize)
        if detection is not None:
            detections.append(detection)
        elif failed is None:
            annotated = image.copy() if rectangle is None else draw_rectangle(image, rectangle)
            failed = CalibrationResult(annotated, None, failure)

    if failed is not None:
        found = len(detections)
        if found == 0:
            return failed
        return replace(failed, failure=f"only {found} of {len(images)} frames worked: {failed.failure}", inconsistent=True)

    combined = _combine(detections)
    annotated = _draw_detection(images[0], combined)
    spread = float(np.ptp([found.positions() for found in detections], axis=0).max())
    if spread > MAX_FRAME_SPREAD_PX:
        return CalibrationResult(annotated, None, f"the frames differ by {spread:.1f} px", inconsistent=True)

    measured = combined.measured()
    config.calibration_config.measured = measured
    config.calibration_config.set_calibrated()
    return CalibrationResult(annotated, measured)


def calibrate(image: np.ndarray, config: UvcCamConfig, *, ksize: int = 3) -> CalibrationResult:
    """Measure the baseplate in one ``image`` and record it in ``config``; see :func:`calibrate_frames`."""
    return calibrate_frames([image], config, ksize=ksize)

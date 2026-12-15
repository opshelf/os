"""Camera calibration for the IO box localizer.

:func:`calibrate` measures the baseplate in an image of the empty IO box: it
finds the strongest axis-aligned rectangle in the Sobel edges (the baseplate,
drawn in red with a yellow line midway between its left and right sides), then
the four screws inside it whose connecting lines meet at right angles (circles
and vertical lines green, horizontal lines purple). The measured pixel values
(screw pitch and radius, baseplate origin and size, centerline) go into the config's
``calibration_config.measured`` section, which is then marked calibrated.

This module reads and writes no files; ``image_processing.py`` is the script
that loads the config and image, calls :func:`calibrate`, and saves the results.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

import cv2
import numpy as np

from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig, UvcCamConfig
from openshelf_os.utils.coordinate import Coordinate

# Drawing colors, in OpenCV's BGR order.
RECTANGLE_COLOR = (0, 0, 255)  # red
CENTER_LINE_COLOR = (0, 255, 255)  # yellow
CIRCLE_COLOR = (0, 255, 0)  # green: the four circles and their vertical connecting lines
HORIZONTAL_LINK_COLOR = (255, 0, 160)  # purple: their horizontal connecting lines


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


def find_circles(
    image: np.ndarray,
    rectangle: Rectangle,
    *,
    min_radius_px: int = 3,
    max_radius_px: int = 12,
    min_distance_px: int = 12,
    edge_threshold: int = 100,
    accumulator_threshold: int = 15,
) -> list[Circle]:
    """Return the circles Hough detection finds inside ``rectangle``, in frame coordinates.

    ``edge_threshold`` is the Canny upper threshold and ``accumulator_threshold``
    the vote count a circle needs; lower it to find fainter circles at the cost of
    more false ones (the four-circle search below tolerates extra candidates).
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    roi = cv2.GaussianBlur(gray[rectangle.top:rectangle.bottom, rectangle.left:rectangle.right], (3, 3), 0)
    found = cv2.HoughCircles(
        roi,
        cv2.HOUGH_GRADIENT,
        dp=1,
        minDist=min_distance_px,
        param1=edge_threshold,
        param2=accumulator_threshold,
        minRadius=min_radius_px,
        maxRadius=max_radius_px,
    )
    if found is None:
        return []
    return [
        Circle(float(x) + rectangle.left, float(y) + rectangle.top, float(radius))
        for x, y, radius in found[0]
    ]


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


def find_orthogonal_circles(
    circles: list[Circle],
    *,
    max_angle_error_deg: float = 5.0,
    min_side_px: float = 20.0,
    max_candidates: int = 15,
) -> CircleQuad | None:
    """Return the four circles whose connecting lines meet at right angles.

    Every set of four candidates that forms a convex quadrilateral with sides of
    at least ``min_side_px`` is scored by its worst corner: how far that corner's
    angle is from 90 degrees. The best set wins if that error is within
    ``max_angle_error_deg``; otherwise there is no answer. Only the
    ``max_candidates`` largest circles are tried, to bound the search.
    """
    candidates = sorted(circles, key=lambda circle: circle.radius, reverse=True)[:max_candidates]
    best: CircleQuad | None = None
    for group in itertools.combinations(candidates, 4):
        points = np.array([[circle.x, circle.y] for circle in group], dtype=np.float32)
        hull = cv2.convexHull(points, returnPoints=False).flatten()
        if len(hull) != 4:
            continue  # one circle lies inside the other three: not a quadrilateral
        corners = tuple(group[index] for index in hull)
        sides = [np.hypot(corners[i].x - corners[(i + 1) % 4].x, corners[i].y - corners[(i + 1) % 4].y) for i in range(4)]
        if min(sides) < min_side_px:
            continue
        error = max(
            abs(90.0 - _corner_angle_deg(corners[i - 1], corners[i], corners[(i + 1) % 4])) for i in range(4)
        )
        if best is None or error < best.angle_error_deg:
            best = CircleQuad(corners, error)

    if best is None or best.angle_error_deg > max_angle_error_deg:
        return None
    return best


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
class CalibrationResult:
    # The input image with what was found drawn on it, for inspection.
    annotated: np.ndarray
    # The values written into the config; None when calibration failed.
    measured: CalibrationConfig.Measured | None
    # Why calibration failed; None when it succeeded.
    failure: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.measured is not None


def calibrate(image: np.ndarray, config: UvcCamConfig, *, ksize: int = 3) -> CalibrationResult:
    """Measure the baseplate in ``image`` and record it in ``config``.

    On success, ``config.calibration_config.measured`` is set and the config is
    marked calibrated; saving it is up to the caller. On failure the config is
    left unchanged and the result's ``failure`` says which step failed. Either
    way the result carries an annotated copy of the image showing what was found.
    """
    rectangles = find_rectangles(image, ksize=ksize)
    if not rectangles:
        return CalibrationResult(image.copy(), None, "no baseplate rectangle found")

    best = rectangles[0]
    annotated = draw_rectangle(image, best)

    quad = find_orthogonal_circles(find_circles(image, best))
    if quad is None:
        return CalibrationResult(annotated, None, "no four screws with right-angled connecting lines")
    annotated = draw_circle_quad(annotated, quad)

    pitch_x, pitch_y = quad.pitch_px()
    measured = CalibrationConfig.Measured(
        screw_pitch_px=Coordinate(x=pitch_x, y=pitch_y),
        base_origin_px=Coordinate(x=best.left, y=best.bottom),
        base_size_px=Coordinate(x=best.right - best.left, y=best.bottom - best.top),
        centerline_px=best.center_x,
        screw_radius_px=float(np.mean([circle.radius for circle in quad.corners])),
    )
    config.calibration_config.measured = measured
    config.calibration_config.set_calibrated()
    return CalibrationResult(annotated, measured)

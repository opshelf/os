"""Geometric types and helpers for the IO box localizer, in image pixels unless noted.

``models.py`` uses these and is itself part of the config, so this module must not
import anything else from ``openshelf_os``.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class Coordinate:
    """A class to represent a 2D coordinate with x and y values"""
    x: float
    y: float

    @property
    def as_tuple(self) -> tuple[float, float]:
        """Return the coordinate as a tuple (x, y)."""
        return (self.x, self.y)

    def distance_to(self, other: Coordinate) -> float:
        """Calculate the Euclidean distance to another coordinate."""
        return ((self.x - other.x) ** 2 + (self.y - other.y) ** 2) ** 0.5


@dataclass(frozen=True)
class Rectangle:
    """An axis-aligned rectangle found in an image, such as the baseplate.

    ``y`` grows downward, so ``top`` is less than ``bottom``. ``score`` is the mean
    of ``side_scores``; higher means stronger edges along the sides.
    """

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


@dataclass(frozen=True)
class Circle:
    """A circle in an image, such as a baseplate screw, given by its center and radius."""

    x: float
    y: float
    radius: float


@dataclass(frozen=True)
class CircleQuad:
    """Four circles at the corners of a near-rectangle, such as the baseplate screws."""

    # Corners in order around the quadrilateral, so consecutive corners are linked.
    corners: tuple[Circle, Circle, Circle, Circle]
    # Largest deviation of a corner angle from 90 degrees.
    angle_error_deg: float

    def links(self) -> list[tuple[Circle, Circle]]:
        """The four connecting lines, each as a pair of consecutive corners."""
        return [(self.corners[i], self.corners[(i + 1) % 4]) for i in range(4)]

    def pitch_px(self) -> tuple[float, float]:
        """Mean length of the horizontal links and of the vertical links, in pixels.

        Needs at least one link of each kind; without one, that mean is NaN.
        """
        horizontal: list[float] = []
        vertical: list[float] = []
        for start, end in self.links():
            length = float(np.hypot(end.x - start.x, end.y - start.y))
            (vertical if is_vertical(start, end) else horizontal).append(length)
        return float(np.mean(horizontal)), float(np.mean(vertical))


@dataclass(frozen=True)
class DetectedShape:
    """The outline of an item found in an image."""

    kind: str  # "circle", "rectangle", or "square" (a body found around a round cap)
    # Centroid in image pixels.
    center: Coordinate
    # Closed outline in image pixels, for cv2.polylines.
    outline: np.ndarray
    # Fraction of the outline covered by binary pixels.
    support: float
    # Full width (x) and height (y), before rotation; both are the diameter for a circle.
    size_px: Coordinate
    # Rectangle rotation in degrees (counterclockwise on screen); 0 for a circle.
    angle_deg: float = 0.0
    # The round cap a square body was found around; None for other shapes.
    cap: DetectedShape | None = None


def is_vertical(start: Circle, end: Circle) -> bool:
    """Return True if the line between the two centers is steeper than 45 degrees."""
    return abs(end.y - start.y) > abs(end.x - start.x)


def corner_angle_deg(previous: Circle, corner: Circle, following: Circle) -> float:
    """Return the angle at ``corner`` between the lines to its two neighbors, 0 to 180 degrees.

    The centers of both neighbors must differ from that of ``corner``; otherwise the
    result is NaN.
    """
    a = np.array([previous.x - corner.x, previous.y - corner.y])
    b = np.array([following.x - corner.x, following.y - corner.y])
    cosine = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    return float(np.degrees(np.arccos(np.clip(cosine, -1.0, 1.0))))

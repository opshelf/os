"""helper functions and classes for coordinate math"""

from dataclasses import dataclass


@dataclass
class Coordinate:
    """A class to represent a 2D coordinate with x and y values"""
    x: float
    y: float

    @property
    def as_tuple(self) -> tuple[float, float]:
        """Return the coordinate as a tuple (x, y)."""
        return (self.x, self.y)

    def distance_to(self, other: "Coordinate") -> float:
        """Calculate the Euclidean distance to another coordinate."""
        return ((self.x - other.x) ** 2 + (self.y - other.y) ** 2) ** 0.5

@dataclass
class Vector:
    """A class to represent a 2D vector with x and y components"""
    coordinate_a: Coordinate
    coordinate_b: Coordinate

    @property
    def x(self) -> float:
        """Return the x component of the vector."""
        return self.coordinate_b.x - self.coordinate_a.x

    @property
    def y(self) -> float:
        """Return the y component of the vector."""
        return self.coordinate_b.y - self.coordinate_a.y

    def magnitude(self) -> float:
        """Calculate the magnitude of the vector."""
        return (self.x ** 2 + self.y ** 2) ** 0.5

    def normalize(self) -> "Vector":
        """Return a normalized (unit length) vector."""
        mag = self.magnitude()
        if mag == 0:
            raise ValueError("Cannot normalize a zero-length vector")
        return Vector(self.x / mag, self.y / mag)
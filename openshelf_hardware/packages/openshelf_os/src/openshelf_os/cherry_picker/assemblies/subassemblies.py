"""Models for what sits on the cherry picker's deck: racks and other labware, laid out as grids
of wells the gripper can reach, and the nested subassemblies whose frames place them."""

import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, Field, PrivateAttr, model_validator

Point = tuple[float, float, float]
# A well name: one row letter, then a column number from 1.
_WELL_NAME = re.compile(r"(?P<row>[A-Za-z])(?P<column>[1-9][0-9]*)")
Matrix = list[list[float]]

IDENTITY: Matrix = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
# The shelf's default transform into the laser's frame: shelf +X is laser -Y, shelf +Y is
# laser -X, and shelf +Z is laser -Z. The laser's Z is its reading, growing down from the
# laser; the shelf's grows up from its floor, so labware heights (a tube top above the floor)
# are positive. Each column is where one shelf axis points in the laser frame.
SHELF_TO_LASER: Matrix = [[0.0, -1.0, 0.0], [-1.0, 0.0, 0.0], [0.0, 0.0, -1.0]]
# How far above the tube top a pick or place stops, in mm: air between the gripper and the tube.
TUBE_TOP_OFFSET_MM = 10


def shelf_to_laser(rotation: list[list[float]]) -> Matrix:
    """The shelf's transform into the laser's frame when the shelf sits turned by the 2D
    rotation matrix `rotation` (in the laser's X, Y) from SHELF_TO_LASER: that turn applied
    after the nominal axes, Z untouched."""
    (c, minus_s), (s, _) = rotation
    turn = [[c, minus_s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]
    return [
        [sum(turn[row][k] * SHELF_TO_LASER[k][col] for k in range(3)) for col in range(3)]
        for row in range(3)
    ]


class SubassemblyName(StrEnum):
    """A part of the cherry picker with its own coordinate frame, nested in its parent's."""

    GRIPPER = "gripper"
    SHELF = "shelf"
    SLOT = "slot"
    LABWARE = "labware"
    LASER = "laser"

class Tube(BaseModel):
    """A tube in a labware well, with its own coordinate frame."""

    name: str
    diameter: float = Field(description="tube diameter, in mm")
    height: float = Field(description="distance from the tube's top to its bottom, in mm")


class Subassembly(BaseModel):
    """A part of the cherry picker with its own coordinate frame, placed in its parent's frame.

    A point in this frame maps into the parent's as `transform · point + (x, y, z)`: `transform`
    turns this frame's axes into the parent's (a rotation or an axis flip), and (x, y, z) is
    where this frame's origin sits in the parent's, in mm.

    Subassemblies form a tree built with attach() and undone with detach(): each child is
    placed in exactly one parent, and one with no parent is the root. Neither link is saved
    with the subassembly: the tree is rebuilt each time the parts are loaded."""

    name: SubassemblyName
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    transform: Matrix = Field(default_factory=lambda: [row[:] for row in IDENTITY])

    # Set by attach(), never saved.
    _parent: "Subassembly | None" = PrivateAttr(default=None)
    _children: list["Subassembly"] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def _validate_transform(self) -> Self:
        """Refuse a transform that is not 3x3, or that cannot be undone (zero determinant):
        a point could not be brought back into this frame through it."""
        if len(self.transform) != 3 or any(len(row) != 3 for row in self.transform):
            raise ValueError(f"{self.name} transform must be a 3x3 matrix")
        if abs(_determinant(self.transform)) < 1e-12:
            raise ValueError(f"{self.name} transform cannot be inverted")
        return self

    @property
    def parent(self) -> "Subassembly | None":
        """The subassembly whose frame this one is placed in; None for the root."""
        return self._parent

    @property
    def children(self) -> list["Subassembly"]:
        """The subassemblies placed directly in this one's frame, in the order attached."""
        return list(self._children)

    def attach(self, child: "Subassembly") -> None:
        """Place `child` in this subassembly's frame. Raises ValueError if `child` already has
        a parent, is this subassembly or one of its ancestors (the tree would loop), or does
        not fit (_check_child); TypeError if this kind of subassembly cannot hold it."""
        if child._parent is not None:
            raise ValueError(f"{child.name} is already placed in {child._parent.name}")
        if any(link is child for link in self._chain()):
            raise ValueError(f"Placing {child.name} in {self.name} would loop the tree")
        self._check_child(child)
        child._parent = self
        self._children.append(child)

    def detach(self, child: "Subassembly") -> None:
        """Take `child` out of this subassembly's frame, leaving it with no parent. Raises
        ValueError if `child` is not one of this subassembly's children."""
        if child._parent is not self:
            raise ValueError(f"{child.name} is not placed in {self.name}")
        self._children = [other for other in self._children if other is not child]
        child._parent = None

    def _check_child(self, child: "Subassembly") -> None:
        """Raise TypeError for a kind of child this subassembly cannot hold, ValueError for one
        it has no room for. A plain one holds anything."""

    def transform_point(self, point: Point, target: "Subassembly") -> Point:
        """`point` (x, y, z in this frame) expressed in `target`'s frame.

        Walks up the parents from this frame to the nearest one both share, then down to
        `target`. Raises ValueError if the two are in separate trees."""
        own_chain = self._chain()
        target_chain = target._chain()
        common = next(
            (link for link in own_chain if any(link is other for other in target_chain)), None
        )
        if common is None:
            raise ValueError(f"{self.name} and {target.name} share no common subassembly")

        for link in own_chain:
            if link is common:
                break
            point = link._to_parent(point)
        down = [link for link in target_chain[: _index(target_chain, common)]]
        for link in reversed(down):
            point = link._from_parent(point)
        return point

    def _chain(self) -> list["Subassembly"]:
        """This subassembly and its ancestors in order, ending at the root."""
        chain = [self]
        while chain[-1]._parent is not None:
            chain.append(chain[-1]._parent)
        return chain

    def _to_parent(self, point: Point) -> Point:
        """`point` in this frame, expressed in the parent's frame."""
        rotated = _multiply(self.transform, point)
        return (rotated[0] + self.x, rotated[1] + self.y, rotated[2] + self.z)

    def _from_parent(self, point: Point) -> Point:
        """`point` in the parent's frame, expressed in this frame."""
        shifted = (point[0] - self.x, point[1] - self.y, point[2] - self.z)
        return _multiply(_inverse(self.transform), shifted)


class Labware(Subassembly):
    """A rectangular grid of wells on the deck, such as a tube rack. A well is named by its row
    letter and column number ("A1", "B4"): rows run along this frame's Y from A, columns
    along its X from 1."""

    name: Literal[SubassemblyName.LABWARE] = SubassemblyName.LABWARE
    labware_name: str = Field(
        description="the definition's name: its file is labware_<labware_name>.json (24well is "
        "labware_24well.json)",
        pattern=r"^[A-Za-z0-9_]+$",
    )
    rows: int = Field(description="rows of wells, lettered A to Z", ge=1, le=26)
    columns: int = Field(description="columns of wells, numbered from 1", ge=1)
    pitch: int = Field(description="distance between neighbouring wells, in mm", gt=0)
    a1: tuple[float, float] = Field(description="x, y of well A1 in this labware's frame, in mm")
    tube: Tube = Field(description="the tube in each well, with its own frame")
    hole_depth: float = Field(description="distance from top of labware to the bottom of the hole, in mm", gt=0)
    height: float = Field(description="distance from the top to the bottom of the labware, in mm", gt=0)
    occupancy_grid: list[list[Literal[0, 1]]] = Field(
        default_factory=list,
        description="one cell per well, rows A, B, ... each holding columns 1, 2, ...: 1 for a "
        "well that holds a tube, 0 for an empty one; every well 1 when not given",
    )
    rack_barcode: str | None = Field(
        default=None,
        description="the barcode of the rack this labware is, while its tray is docked under the "
        "cherry picker; None for labware placed by hand",
    )

    @model_validator(mode="after")
    def _fill_occupancy_grid(self) -> Self:
        """Set every well to 1 when no occupancy grid was given, and refuse one that is not
        `rows` lists of `columns` cells."""
        if not self.occupancy_grid:
            self.occupancy_grid = [[1] * self.columns for _ in range(self.rows)]
        elif len(self.occupancy_grid) != self.rows or any(
            len(row) != self.columns for row in self.occupancy_grid
        ):
            raise ValueError(
                f"occupancy_grid must be {self.rows} rows of {self.columns} wells"
            )
        return self

    @property
    def tube_top(self) -> float:
        """The z-coordinate of the top of a tube in this labware, in the labware's frame."""
        return self.height - self.hole_depth + self.tube.height

    @property
    def tube_top_offset(self) -> float:
        """The z-coordinate, in the labware's frame, where a pick or place stops: TUBE_TOP_OFFSET_MM
        above the tube top, leaving air between the gripper and the tube. This frame's Z grows up
        from the shelf floor, so higher is more; in the gripper's, whose Z grows down, it is that
        much less."""
        return self.tube_top + TUBE_TOP_OFFSET_MM

    def well_index(self, well: str) -> tuple[int, int]:
        """The row and column of `well` ("A1", "b4", ...), each counted from 0: A1 is (0, 0),
        B4 is (1, 3). This is the cell of `occupancy_grid` for that well.

        Raises ValueError for a name that is not one letter followed by a column number, or
        a well outside this labware's rows and columns."""
        match = _WELL_NAME.fullmatch(well)
        if match is None:
            raise ValueError(f"{well!r} is not a well name such as A1")
        row = ord(match["row"].upper()) - ord("A")
        column = int(match["column"]) - 1
        if row >= self.rows or column >= self.columns:
            last = f"{chr(ord('A') + self.rows - 1)}{self.columns}"
            raise ValueError(f"Well {well} is outside this labware, which runs from A1 to {last}")
        return row, column

    def first_well(self, *, occupied: bool) -> str | None:
        """The name of the first well, in reading order (A1, A2, ... then B1, ...), that
        `occupancy_grid` marks as holding a tube (`occupied`) or as empty; None when none
        does."""
        for row, cells in enumerate(self.occupancy_grid):
            for column, cell in enumerate(cells):
                if (cell == 1) == occupied:
                    return f"{chr(ord('A') + row)}{column + 1}"
        return None

    def well_position(self, well: str) -> tuple[float, float]:
        """The x, y of `well` ("A1", "b4", ...) in this labware's frame, in mm: A1 is `a1`,
        and each row letter or column number past it is `pitch` further along Y or X.

        Raises ValueError as well_index() does."""
        row, column = self.well_index(well)
        return (self.a1[0] + column * self.pitch, self.a1[1] + row * self.pitch)


class Slot(Subassembly):
    """A slot on a shelf, placed in the shelf's frame. It has at most one child: the labware
    in it."""

    id: int = Field(description="slot number, starting at 1", ge=1)
    name: Literal[SubassemblyName.SLOT] = SubassemblyName.SLOT

    @property
    def labware(self) -> Labware | None:
        """The labware attached to this slot; None when it is empty."""
        children = self.children
        return children[0] if children else None  # _check_child admits only a labware

    def _check_child(self, child: Subassembly) -> None:
        """Refuse anything but a labware, and any child once the slot has one."""
        if not isinstance(child, Labware):
            raise TypeError(f"Slot {self.id} holds labware, not {child.name}")
        if self.children:
            raise ValueError(f"Slot {self.id} already holds {self.children[0].name}")

    @property
    def is_occupied(self) -> bool:
        """True when this slot has a labware in it."""
        return self.labware is not None


class Shelf(Subassembly):
    """A shelf on the deck with room for `num_slots` slots, each attached in the shelf's
    frame."""

    name: Literal[SubassemblyName.SHELF] = SubassemblyName.SHELF
    transform: Matrix = Field(default_factory=lambda: [row[:] for row in SHELF_TO_LASER])
    num_slots: int = Field(description="slots the shelf has room for", default=4, ge=0)
    pitch: float = Field(
        description="distance between neighbouring slots along the shelf's Y, in mm", default=115.0
    )

    @property
    def slots(self) -> list[Slot]:
        """The slots attached to this shelf, in the order attached."""
        return [child for child in self.children if isinstance(child, Slot)]

    def _check_child(self, child: Subassembly) -> None:
        """Refuse anything but a slot, and a slot beyond num_slots."""
        if not isinstance(child, Slot):
            raise TypeError(f"{self.name} holds slots, not {child.name}")
        if len(self.slots) >= self.num_slots:
            raise ValueError(f"{self.name} has room for only {self.num_slots} slots")

    def slot_from_id(self, id: int) -> Slot:
        """The slot with the given number, or None when this shelf has no such slot."""
        slot = next((slot for slot in self.slots if slot.id == id), None)
        if slot is None:
            raise ValueError(f"Slot {id} not found on shelf {self.name}")
        return slot


def _index(chain: list[Subassembly], link: Subassembly) -> int:
    """Where `link` (the very object, not an equal one) sits in `chain`."""
    return next(i for i, other in enumerate(chain) if other is link)


def _multiply(matrix: Matrix, point: Point) -> Point:
    """`matrix` · `point` for a 3x3 matrix."""
    return (
        matrix[0][0] * point[0] + matrix[0][1] * point[1] + matrix[0][2] * point[2],
        matrix[1][0] * point[0] + matrix[1][1] * point[1] + matrix[1][2] * point[2],
        matrix[2][0] * point[0] + matrix[2][1] * point[1] + matrix[2][2] * point[2],
    )


def _determinant(m: Matrix) -> float:
    """The determinant of a 3x3 matrix."""
    return (
        m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
        - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
        + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
    )


def _inverse(m: Matrix) -> Matrix:
    """The inverse of an invertible 3x3 matrix (its adjugate over its determinant)."""
    det = _determinant(m)
    return [
        [
            (m[1][1] * m[2][2] - m[1][2] * m[2][1]) / det,
            (m[0][2] * m[2][1] - m[0][1] * m[2][2]) / det,
            (m[0][1] * m[1][2] - m[0][2] * m[1][1]) / det,
        ],
        [
            (m[1][2] * m[2][0] - m[1][0] * m[2][2]) / det,
            (m[0][0] * m[2][2] - m[0][2] * m[2][0]) / det,
            (m[0][2] * m[1][0] - m[0][0] * m[1][2]) / det,
        ],
        [
            (m[1][0] * m[2][1] - m[1][1] * m[2][0]) / det,
            (m[0][1] * m[2][0] - m[0][0] * m[2][1]) / det,
            (m[0][0] * m[1][1] - m[0][1] * m[1][0]) / det,
        ],
    ]

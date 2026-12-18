"""Models for what sits on the cherry picker's deck: racks and other labware, laid out as grids
of wells the gripper can reach."""

from pydantic import BaseModel, Field


class Labware(BaseModel):
    """A rectangular grid of wells on the deck, such as a tube rack."""

    rows: int = Field(ge=1)
    columns: int = Field(ge=1)
    pitch: int = Field(gt=0)  # distance between neighbouring wells, in mm
    origin_x: float  # gantry X of the first well, in mm
    origin_y: float  # gantry Y of the first well, in mm
    height: float  # top of the labware, in mm

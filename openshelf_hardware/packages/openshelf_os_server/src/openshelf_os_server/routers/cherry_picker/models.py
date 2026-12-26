"""Request and response bodies of the cherry picker API."""

from __future__ import annotations

from typing import Any, Literal

from openshelf_os.cherry_picker.hardware.gantry import SWEEP_FEED_MM_S
from openshelf_os.cherry_picker.models import CherryPickerMotorName, MotorUnit
from pydantic import BaseModel, Field, model_validator

from openshelf_os_server.core.cherry_picker_shelf import CHERRY_PICKER_SIDE


class CherryPickerMotorState(BaseModel):
    """One motor as the motors table shows it."""

    name: CherryPickerMotorName
    unit: MotorUnit
    connected: bool = Field(description="Whether the drive answered a position read.")
    position: float | None = Field(
        description="Position in `unit`; null when the drive did not answer or the gripper is not homed."
    )
    homed: bool | None = Field(description="Null for the revolute, which has no home.")
    minimum: float = Field(description="Lowest target a move may ask for, in `unit`.")
    maximum: float = Field(description="Highest target a move may ask for, in `unit`.")


class CherryPickerMotorsResponse(BaseModel):
    """Every cherry picker motor, or why they were not read."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    busy: bool = Field(description="A cherry picker motion is running, so the motors were not read.")
    motors: list[CherryPickerMotorState] = Field(default_factory=list)


class CherryPickerHomingResponse(BaseModel):
    """Which cherry picker motors still need homing."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    unhomed: list[CherryPickerMotorName] = Field(
        default_factory=list,
        description="Motors with a home that are not homed, in the order to home them one by one.",
    )


class CherryPickerMoveRequest(BaseModel):
    """An absolute target for one motor."""

    position: float = Field(allow_inf_nan=False, description="Target in the motor's unit.")
    z_guard: bool = Field(
        default=True, description="False lets X or Y move with Z lowered, for this move only."
    )


class CherryPickerJogRequest(BaseModel):
    """A signed increment for one motor."""

    delta: float = Field(allow_inf_nan=False, description="Increment in the motor's unit; negative moves back.")
    z_guard: bool = Field(
        default=True, description="False lets X or Y move with Z lowered, for this jog only."
    )


class CherryPickerMoveResponse(BaseModel):
    """A move that finished."""

    success: bool
    motor: CherryPickerMotorName


class CherryPickerLaserResponse(BaseModel):
    """The laser's distance now, or why there is none."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    fitted: bool = Field(description="Whether the config turns the cherry picker's laser on.")
    busy: bool = Field(description="A cherry picker motion is running, so the laser was not read.")
    connected: bool = Field(default=False, description="Whether the laser answered.")
    distance_mm: float | None = Field(default=None, description="The laser's raw distance reading, in mm.")
    in_range: bool = Field(default=False, description="Whether the distance is a real return, within the laser's range.")


class CherryPickerHomeResponse(BaseModel):
    """A home that finished."""

    success: bool


class CherryPickerPositionRequest(BaseModel):
    """A gantry position: where the gripper goes, and how deep it reaches. An axis left out (or
    null) stays where it is."""

    x_mm: float | None = Field(
        default=None, allow_inf_nan=False, description="Gantry X, in mm from home."
    )
    y_mm: float | None = Field(
        default=None, allow_inf_nan=False, description="Gantry Y, in mm from home."
    )
    z_mm: float | None = Field(
        default=None, allow_inf_nan=False, description="Gantry Z, in mm below fully up."
    )


# A well name as Labware.well_position takes it: one row letter, then a column number from 1.
WELL_PATTERN = r"^[A-Za-z][1-9][0-9]*$"


class CherryPickerWellRequest(BaseModel):
    """A well in the labware on one shelf slot."""

    slot_id: int = Field(ge=1, description="Shelf slot number, from 1.")
    well: str = Field(pattern=WELL_PATTERN, description="Well name: row letter, then column (A1).")


class CherryPickerTubeRequest(BaseModel):
    """A well in the labware on one shelf slot, or none for the next one in reading order."""

    slot_id: int = Field(ge=1, description="Shelf slot number, from 1.")
    well: str | None = Field(
        default=None,
        pattern=WELL_PATTERN,
        description="Well name: row letter, then column (A1). Null or left out: the first well "
        "(A1, A2, ... then B1, ...) that holds a tube for a pick, or is empty for a place.",
    )


class CherryPickerTubeResponse(BaseModel):
    """A tube pick or place that finished, and the well it used."""

    success: bool
    well: str = Field(description="The well picked from or placed in.")


class CherryPickerCherryPickRequest(BaseModel):
    """Where a tube is picked from and where it is placed."""

    from_slot_id: int = Field(ge=1, description="Shelf slot the tube is picked from.")
    from_well: str = Field(pattern=WELL_PATTERN, description="Well the tube is picked from.")
    to_slot_id: int = Field(ge=1, description="Shelf slot the tube is placed in.")
    to_well: str = Field(pattern=WELL_PATTERN, description="Well the tube is placed in.")


class CherryPickerActionResponse(BaseModel):
    """A safe move, pick or place that finished."""

    success: bool


class CherryPickerLaserCalibrationResponse(BaseModel):
    """The laser calibration being set up, and where the laser sits now."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    gantry: tuple[float, float, float] | None = Field(
        default=None, description="Gantry X, Y, Z in mm with the tube gripper over the mark; null until set."
    )
    laser: tuple[float, float, float] | None = Field(
        default=None, description="Gantry X, Y, Z in mm with the laser over the mark; null until set."
    )
    laser_reading_mm: float | None = Field(
        default=None, description="Laser distance taken with the laser side; null when none was taken."
    )
    laser_position: tuple[float, float, float] | None = Field(
        default=None, description="The laser's current X, Y, Z in the gantry's frame, in mm."
    )


class CherryPickerLaserOffsetRequest(BaseModel):
    """Where the laser sits in the gantry's frame, entered by hand."""

    x_mm: float = Field(allow_inf_nan=False, description="Laser X offset in the gantry's frame, in mm.")
    y_mm: float = Field(allow_inf_nan=False, description="Laser Y offset in the gantry's frame, in mm.")
    z_mm: float = Field(allow_inf_nan=False, description="Laser Z offset in the gantry's frame, in mm.")


class CherryPickerLaserSweepRequest(BaseModel):
    """One laser sweep: the axis to fly, where from and to, and where the other axis holds."""

    axis: Literal[CherryPickerMotorName.X, CherryPickerMotorName.Y]
    start_mm: float = Field(allow_inf_nan=False, description="Where the sweep starts on `axis`, in mm.")
    end_mm: float = Field(allow_inf_nan=False, description="Where the sweep ends on `axis`, in mm.")
    fixed_mm: float = Field(
        allow_inf_nan=False, description="Where the other of X and Y holds during the sweep, in mm."
    )
    feed_mm_s: float = Field(
        default=SWEEP_FEED_MM_S, gt=0, le=50, allow_inf_nan=False, description="Sweep speed, in mm/s."
    )


class CherryPickerLaserSweepSample(BaseModel):
    """One laser reading taken during a sweep."""

    position_mm: float = Field(description="Encoder position read just after the laser reading, in mm.")
    beam_position_mm: float = Field(
        description="Where the beam was for the reading: the encoder position corrected for the read lag, in mm."
    )
    depth_mm: float | None = Field(description="Laser distance in mm; null when nothing was in range.")
    elapsed_s: float = Field(description="Time since the sweep started, in seconds.")


class CherryPickerLaserSweepResponse(BaseModel):
    """A finished laser sweep and every reading in it."""

    axis: CherryPickerMotorName
    start_mm: float
    end_mm: float
    fixed_mm: float
    feed_mm_s: float
    rpm: int = Field(description="Drive speed the feed was set as.")
    capture_latency_s: float = Field(description="Read lag the beam positions were corrected by, in seconds.")
    dropped_slow_reads: int = Field(description="Readings dropped because the encoder answered too late to place them.")
    failed_reads: int = Field(description="Readings skipped because the laser or encoder reply was garbled or missing.")
    duration_s: float = Field(description="How long the flight took, without the moves before it or the home after.")
    samples: list[CherryPickerLaserSweepSample]


class _HighToLowSweep(BaseModel):
    """A shelf calibration sweep line: from `start_mm` down to a lower `end_mm`."""

    line: int = Field(ge=0, le=7, description="Which line this is; running a line again replaces it.")
    start_mm: float = Field(allow_inf_nan=False, description="Where the sweep starts, in mm: the high end.")
    end_mm: float = Field(allow_inf_nan=False, description="Where the sweep ends, in mm: the low end.")
    feed_mm_s: float = Field(
        default=SWEEP_FEED_MM_S, gt=0, le=50, allow_inf_nan=False, description="Sweep speed, in mm/s."
    )

    @model_validator(mode="after")
    def _runs_high_to_low(self) -> _HighToLowSweep:
        """Refuse a line that does not run from high to low: the detection reads it that way."""
        if not self.start_mm > self.end_mm:
            raise ValueError("start_mm must be above end_mm")
        return self


class CherryPickerShelfEdgeRequest(_HighToLowSweep):
    """One Y sweep towards the shelf, at gantry X `x_mm`."""

    x_mm: float = Field(allow_inf_nan=False, description="Gantry X the Y sweep runs at, in mm.")


class CherryPickerSlotDividerRequest(_HighToLowSweep):
    """One X sweep across the slot dividers, at gantry Y `y_mm`."""

    y_mm: float = Field(allow_inf_nan=False, description="Gantry Y the X sweep runs at, in mm.")


class CherryPickerShelfEdgeLine(BaseModel):
    """What one Y sweep found."""

    line: int
    x_mm: float
    edge_y_mm: float | None = Field(description="Gantry Y where the laser first met the shelf; null when it did not.")
    surface_mm: float | None = Field(description="The shelf's laser reading past the edge, in mm.")
    samples: list[CherryPickerLaserSweepSample]


class CherryPickerSlotDivider(BaseModel):
    """One divider an X sweep crossed."""

    falling_mm: float | None = Field(description="Gantry X of the face the sweep left by, where the reading increases; the next slot starts here.")
    rising_mm: float | None = Field(description="Gantry X of the face the sweep met first, where the reading drops.")
    width_mm: float | None
    width_checked: bool = Field(description="Whether both faces stood next to shelf floor, so the width can be judged.")


class CherryPickerDividerLine(BaseModel):
    """What one X sweep found."""

    line: int
    y_mm: float
    floor_mm: float | None = Field(description="The shelf floor's laser reading, in mm.")
    dividers: list[CherryPickerSlotDivider]
    samples: list[CherryPickerLaserSweepSample]


class CherryPickerShelfFit(BaseModel):
    """The shelf the lines put together, in gantry X and Y; Save places the shelf here."""

    x_mm: float
    y_mm: float
    rotation_deg: float = Field(description="The front edge's turn off the gantry's -X; positive turns the shelf's +Y towards the gantry's -Y.")
    rotation: list[list[float]] = Field(description="That turn as a 2D rotation matrix in gantry X, Y.")
    num_slots: int
    pitch_mm: float
    expected_pitch_mm: float
    residuals_mm: list[float] = Field(description="Each divider's falling face against the even pitch.")
    floor_mm: float = Field(description="The shelf floor's laser reading: Save makes it the shelf's Z in the laser's frame.")
    edge_residual_mm: float = Field(description="Farthest an edge line's point lies from the fitted front edge.")
    line_spread_mm: float
    agreement_tolerance_mm: float
    divider_skew_deg: float | None = Field(description="The first divider's turn off square to the front edge.")
    widths_ok: bool


class CherryPickerSavedSlot(BaseModel):
    """A slot of the saved shelf."""

    id: int
    y_mm: float = Field(description="Where the slot starts along the shelf's Y, in mm.")
    occupied: bool


class CherryPickerSavedShelf(BaseModel):
    """The shelf as it is saved now, in the laser's frame."""

    x_mm: float
    y_mm: float
    z_mm: float
    rotation_deg: float = Field(description="The shelf's turn off the gantry's -X; positive turns the shelf's +Y towards the gantry's -Y.")
    num_slots: int
    pitch_mm: float
    slots: list[CherryPickerSavedSlot]


class CherryPickerShelfCalibrationResponse(BaseModel):
    """The shelf calibration being set up, and the shelf as saved."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    edge_lines: list[CherryPickerShelfEdgeLine] = Field(default_factory=list)
    divider_lines: list[CherryPickerDividerLine] = Field(default_factory=list)
    fit: CherryPickerShelfFit | None = Field(
        default=None, description="The shelf the lines put together; null until they are enough to save."
    )
    shelf: CherryPickerSavedShelf | None = None


class CherryPickerSlotLabware(BaseModel):
    """The labware in a slot."""

    key: str | None = Field(description="The definition it was placed from; null when that file has changed since.")
    rows: int
    columns: int
    pitch_mm: float
    tube: str
    occupancy_grid: list[list[int]] = Field(
        description="One cell per well, rows A, B, ... each holding columns 1, 2, ...: 1 for a well that holds a tube, 0 for an empty one."
    )


class CherryPickerSlot(BaseModel):
    """One slot of the shelf, and where its origin is."""

    id: int
    shelf_x_mm: float = Field(description="The slot's origin in shelf frame, in mm.")
    shelf_y_mm: float
    gantry_x_mm: float = Field(description="The slot's origin in gantry frame's frame: where Move takes X and Y.")
    gantry_y_mm: float
    gantry_z_mm: float
    labware: CherryPickerSlotLabware | None


class CherryPickerSlotsResponse(BaseModel):
    """The shelf's slots, and the labware definitions that can go in them."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    labware: list[str] = Field(default_factory=list, description="Labware definition names, for Add Labware.")
    slots: list[CherryPickerSlot] = Field(default_factory=list)


class CherryPickerAddLabwareRequest(BaseModel):
    """The labware definition to place in a slot."""

    labware: str = Field(min_length=1, description="A name from the slots response's `labware`.")
    replace: bool = Field(default=False, description="Take out any labware already in the slot first.")


class CherryPickerWellOccupancyRequest(BaseModel):
    """Whether a well holds a tube."""

    occupied: bool = Field(description="True when the well holds a tube, false when it is empty.")


class CherryPickerShelfAssignmentRequest(BaseModel):
    """The front-module shelf to give the cherry picker."""

    shelf_idx: int | None = Field(
        default=None, ge=0, description="A front-module shelf of the storage grid; the top one (largest index) when left out."
    )


class CherryPickerShelfAssignment(BaseModel):
    """The shelf assigned to the cherry picker, its cells, and which cell sits under each slot."""

    enabled: bool = Field(description="Whether this robot's config enables the cherry picker.")
    side: str = Field(default=CHERRY_PICKER_SIDE.value, description="The cherry picker works over the front module.")
    shelf_idx: int | None = Field(default=None, description="The assigned shelf; null when none is.")
    top_shelf_idx: int | None = Field(
        default=None,
        description="The top front shelf (largest index): the default shelf, assigned at startup when none is and it is free.",
    )
    cells: list[int] = Field(default_factory=list, description="The assigned shelf's cells, in index order.")
    slot_count: int | None = Field(default=None, description="The cherry picker's calibrated slots; null without a running cherry picker.")
    slot_cells: dict[int, int] | None = Field(
        default=None,
        description="The cell under each slot, by slot id; null unless the shelf has exactly one cell per slot.",
    )


class CherryPickerRackRequest(BaseModel):
    """A rack to register."""

    barcode: str = Field(min_length=1, description="The rack's own barcode, as scanned.")
    labware: str = Field(min_length=1, description="A name from the slots response's `labware`.")
    occupancy_grid: list[list[int]] | None = Field(
        default=None,
        description="One cell per well, rows A, B, ... each holding columns 1, 2, ...: 1 for a well that holds a tube, 0 for an empty one. Left out, `filled` sets every well.",
    )
    filled: bool = Field(
        default=True,
        description="With no occupancy_grid: true for every well holding a tube, false for every well empty. Unused with an occupancy_grid.",
    )


class CherryPickerRack(BaseModel):
    """A registered rack."""

    barcode: str
    labware: str
    occupancy_grid: list[list[int]] = Field(
        description="The rack's grid as of its last undock; while docked, the slot's labware holds the live grid."
    )
    home: dict[str, Any] | None = Field(
        default=None,
        description="The Labware cell its tray is stored in: side, shelf_idx, cell_idx; null when not stored.",
    )
    dock_status: str | None = Field(
        default=None,
        description="docking, docked, undocking or transfer_failed while its tray is away from its Labware cell for the cherry picker; null when it is not.",
    )
    docked_slot_id: int | None = Field(default=None, description="The cherry picker slot its tray is docked under, or moving to or from.")


class CherryPickerRacksResponse(BaseModel):
    """Every registered rack, by barcode."""

    racks: list[CherryPickerRack]


class CherryPickerDockRequest(BaseModel):
    """The cherry picker slot to dock a rack's tray under."""

    slot_id: int = Field(ge=1, description="A slot from the slots response; the tray goes to the cell under it.")

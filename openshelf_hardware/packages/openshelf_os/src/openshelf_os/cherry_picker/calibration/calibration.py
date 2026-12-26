"""The cherry picker's calibrations, set up step by step from the dev UI: where the laser sits
relative to the tube gripper, and where the shelf and its slots are, found by laser sweeps."""

import logging

from openshelf_os.cherry_picker.assemblies.subassembly_manager import SubassemblyManager
from openshelf_os.cherry_picker.calibration import shelf_detection
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.hardware.gantry import (
    SWEEP_FEED_MM_S,
    CherryPickerGantry,
    MotionLock,
)
from openshelf_os.cherry_picker.hardware.laser import CherryPickerLaser
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorName,
    DividerLine,
    GantryLaserCal,
    LaserSweep,
    RefusalCode,
    ShelfCal,
    ShelfEdgeLine,
    ShelfFit,
)
from openshelf_os.cherry_picker.utility import forget_line, require_high_to_low

LOG = logging.getLogger(__name__)


class CherryPickerCalibration:
    """The laser and shelf calibrations: each step's results kept in `laser_cal` and
    `shelf_cal` until the API restarts, and saved to `subassembly_manager` when set. Each step
    holds `motion_lock`. `laser` is None when the config leaves it off."""

    def __init__(
        self,
        gantry: CherryPickerGantry,
        laser: CherryPickerLaser | None,
        subassembly_manager: SubassemblyManager,
        motion_lock: MotionLock,
    ) -> None:
        """Calibrate with these parts, starting with nothing recorded."""
        self.gantry = gantry
        self.laser = laser
        self.subassembly_manager = subassembly_manager
        self._motion_lock = motion_lock
        # The laser calibration being set up from the dev UI; kept until the API restarts.
        self.laser_cal = GantryLaserCal()
        # The shelf calibration being set up from the dev UI; kept until the API restarts.
        self.shelf_cal = ShelfCal()

    # Laser calibration

    async def set_gantry_position(self) -> tuple[float, float, float]:
        """Record the gantry's X, Y, Z now, with the tube gripper over the calibration mark, as
        laser_cal's gantry side, and return it. Refused with NOT_HOMED for an unhomed axis, and
        BUSY while a cherry picker motion runs (a moving axis has no position to record)."""
        with self._motion_lock.exclusive(motion=False):
            position = await self.gantry.xyz_position()
        self.laser_cal.gantry = position
        return position

    async def set_laser_position(self) -> tuple[float, float, float]:
        """Record the gantry's X, Y, Z now, with the laser over the same mark, as laser_cal's
        laser side, with the distance read from the laser, and return the position.

        Refused with LASER_NOT_FITTED when the config leaves the laser off, and as
        set_gantry_position() is; a laser that does not answer raises its bus error and records
        nothing."""
        laser = self._require_laser()
        with self._motion_lock.exclusive(motion=False):
            position = await self.gantry.xyz_position()
            laser_reading_mm = (await laser.read()).distance_mm
        self.laser_cal.laser = position
        self.laser_cal.laser_reading_mm = laser_reading_mm
        return position

    def set_laser_calibration(self) -> tuple[float, float, float]:
        """Place the laser at laser_cal's offset in the gantry's frame and save it (see
        SubassemblyManager.calibrate_laser), and return the new position. Refused with
        LASER_CALIBRATION_INCOMPLETE unless both sides and a laser reading are set (Z needs the
        reading), and BUSY while a cherry picker motion runs, since well targets would shift
        under it."""
        cal = self.laser_cal
        if cal.gantry is None or cal.laser is None or cal.laser_reading_mm is None:
            raise CherryPickerRefusal(
                RefusalCode.LASER_CALIBRATION_INCOMPLETE,
                "Set the gantry and the laser positions, with a laser reading, first",
            )
        with self._motion_lock.exclusive(motion=False):
            position = self.subassembly_manager.calibrate_laser(self.laser_cal)
        LOG.info("Laser calibrated at x=%.2f y=%.2f z=%.2f mm in the gantry frame", *position)
        return position

    def set_laser_offset(self, x_mm: float, y_mm: float, z_mm: float) -> None:
        """Place the laser at (`x_mm`, `y_mm`, `z_mm`) in the gantry's frame, entered by hand
        in place of a measured calibration, and save it (see
        SubassemblyManager.set_laser_offset). Refused with BUSY while a cherry picker motion
        runs, since well targets would shift under it."""
        with self._motion_lock.exclusive(motion=False):
            self.subassembly_manager.set_laser_offset(x_mm, y_mm, z_mm)
        LOG.info("Laser offset set by hand to x=%.2f y=%.2f z=%.2f mm", x_mm, y_mm, z_mm)

    # Laser sweeps

    async def sweep_laser(
        self,
        axis: CherryPickerMotorName,
        start_mm: float,
        end_mm: float,
        fixed_mm: float,
        *,
        feed_mm_s: float = SWEEP_FEED_MM_S,
    ) -> LaserSweep:
        """Raise Z, fly `axis` (X or Y) from `start_mm` to `end_mm` with the other held at
        `fixed_mm` and the laser read all the way, then home the gantry (see
        CherryPickerGantry.sweep). A reading the laser cannot place in its range is kept as no
        depth.

        Refused with LASER_NOT_FITTED when the config leaves the laser off, BUSY while another
        cherry picker motion runs, and as CherryPickerGantry.sweep is."""
        laser = self._require_laser()

        async def read_depth(timeout_s: float | None) -> float | None:
            """The laser's distance in mm, or None when it saw nothing in range."""
            reading = await laser.read(timeout_s=timeout_s)
            return reading.distance_mm if reading.in_range else None

        with self._motion_lock.exclusive():
            return await self.gantry.sweep(
                axis, start_mm, end_mm, fixed_mm, read_depth, feed_mm_s=feed_mm_s
            )

    # Shelf calibration

    async def find_shelf_edge(
        self, line: int, x_mm: float, start_mm: float, end_mm: float, *,
        feed_mm_s: float = SWEEP_FEED_MM_S,
    ) -> ShelfEdgeLine:
        """Sweep Y from `start_mm` down to `end_mm` (the open side towards the shelf) at gantry
        X `x_mm`, find where the laser first meets the shelf (shelf_detection.find_front_edge),
        and keep it as shelf_cal's edge line `line`. A line that finds no edge is kept too,
        with no edge, so the operator can see its trace.

        Line 0 starts a new set: every earlier edge line is dropped first. Any other line drops
        its own earlier result first. So a sweep that fails leaves no line behind it, old or
        new, for Save to fit.

        Raises ValueError unless the sweep runs from high Y to low. Refused and failing as
        sweep_laser() is."""
        require_high_to_low(start_mm, end_mm)
        forget_line(self.shelf_cal.edge_lines, line)
        sweep = await self.sweep_laser(
            CherryPickerMotorName.Y, start_mm, end_mm, x_mm, feed_mm_s=feed_mm_s
        )
        found = shelf_detection.find_front_edge(sweep, x_mm)
        self.shelf_cal.edge_lines[line] = found
        LOG.info("Shelf edge line %d at x=%.1f mm: edge y=%s", line, x_mm, found.edge_y_mm)
        return found

    async def find_slot_dividers(
        self, line: int, y_mm: float, start_mm: float, end_mm: float, *,
        feed_mm_s: float = SWEEP_FEED_MM_S,
    ) -> DividerLine:
        """Sweep X from `start_mm` down to `end_mm` at gantry Y `y_mm`, find the slot dividers
        it crosses (shelf_detection.find_dividers), and keep them as shelf_cal's divider line
        `line`. Earlier lines are dropped as for find_shelf_edge().

        Raises ValueError unless the sweep runs from high X to low: which face of a divider is
        its falling one depends on the direction. Refused and failing as sweep_laser() is."""
        require_high_to_low(start_mm, end_mm)
        forget_line(self.shelf_cal.divider_lines, line)
        sweep = await self.sweep_laser(
            CherryPickerMotorName.X, start_mm, end_mm, y_mm, feed_mm_s=feed_mm_s
        )
        found = shelf_detection.find_dividers(sweep, y_mm)
        self.shelf_cal.divider_lines[line] = found
        LOG.info(
            "Divider line %d at y=%.1f mm: falling faces %s",
            line, y_mm, [divider.falling_mm for divider in found.dividers],
        )
        return found

    def set_shelf_calibration(self) -> ShelfFit:
        """Fit the shelf to shelf_cal's lines (shelf_detection.fit_shelf), place the shelf and
        its slots there and save them (SubassemblyManager.calibrate_shelf), and return the fit.

        Refused with SHELF_CALIBRATION_INCOMPLETE as fit_shelf is, SLOT_OCCUPIED when a slot
        the fit drops holds labware, and BUSY while a cherry picker motion runs, since well
        targets would shift under it."""
        fit = shelf_detection.fit_shelf(self.shelf_cal)
        with self._motion_lock.exclusive(motion=False):
            self.subassembly_manager.calibrate_shelf(fit)
        LOG.info(
            "Shelf calibrated at x=%.2f y=%.2f mm with %d slots %.2f mm apart",
            fit.x_mm, fit.y_mm, fit.num_slots, fit.pitch_mm,
        )
        return fit

    def _require_laser(self) -> CherryPickerLaser:
        """The laser; refused with LASER_NOT_FITTED when the config leaves it off."""
        if self.laser is None:
            raise CherryPickerRefusal(
                RefusalCode.LASER_NOT_FITTED, "The cherry picker laser is off in config"
            )
        return self.laser

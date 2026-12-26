"""The cherry picker: picks tubes out of racks and places them in other racks.

It owns the gantry (X, Y, Z), the tube gripper and the revolute: their lifecycle, one-motor
control, and picking and placing tubes. What the slots hold (`slots`) and calibration
(`calibration`) are parts of their own. Every motion holds the gantry's motion lock
(`gantry.motion_lock`).
"""

import contextlib
import logging
import math
from collections.abc import AsyncIterator, Callable

from hardware.controller import SharedModbusController, bounded_transactions
from hardware.curtain import MotionSafetyInterlock
from hardware.exceptions import CommunicationError, ModbusError, MotorError

from openshelf_os.cherry_picker.assemblies.slot_contents import SlotContents
from openshelf_os.cherry_picker.assemblies.subassembly_manager import SubassemblyManager
from openshelf_os.cherry_picker.calibration.calibration import CherryPickerCalibration
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.hardware.gantry import (
    SAFE_Z_MM,
    XY_IN_PLACE_TOLERANCE_MM,
    Z_UP_TOLERANCE_MM,
    CherryPickerGantry,
)
from openshelf_os.cherry_picker.hardware.laser import CherryPickerLaser
from openshelf_os.cherry_picker.hardware.revolute import Revolute
from openshelf_os.cherry_picker.hardware.tube_gripper import TubeGripper
from openshelf_os.cherry_picker.models import (
    CherryPickerConfig,
    CherryPickerMotorName,
    LaserReading,
    MotorReading,
    MotorUnit,
    RefusalCode,
)
from openshelf_os.exceptions import ConfigError

LOG = logging.getLogger(__name__)

# A status read is one try with this timeout, so a silent drive cannot hold the bus.
READ_TIMEOUT_S = 0.3


class CherryPicker:
    """The whole cherry picker: `gantry`, `tube_gripper`, `revolute` and `laser` (None unless
    fitted), the deck's subassemblies and labware (`subassembly_manager`), the parts built on
    them, `slots` (SlotContents) and `calibration` (CherryPickerCalibration), and the tube
    moves between them. One cherry picker motion runs at a time (`gantry.motion_lock`)."""

    def __init__(
        self,
        motorcontroller: SharedModbusController,
        config: CherryPickerConfig,
        safety: MotionSafetyInterlock | None = None,
        subassembly_manager: SubassemblyManager | None = None,
    ) -> None:
        """Build every motor from `config` (robot.cherry_picker in config.json). Nothing is sent
        to the drives: call initialize() before the first move. Raises ConfigError if the
        config has the cherry picker disabled. `safety` is passed on to the gantry motors.

        `subassembly_manager` holds the deck's subassemblies and labware; when None, one is
        loaded from the robot's calibration folder (data/calibration[/<mode>]/cherry_picker,
        which saves the shelf there on the first load) and the shipped labware defaults."""
        if not config.enabled:
            raise ConfigError("The cherry picker is disabled in config")
        self.subassembly_manager = subassembly_manager or SubassemblyManager()
        self.config = config
        self._controller = motorcontroller
        self.gantry = CherryPickerGantry(
            motorcontroller, config.motors, safety, z_guard_enabled=config.z_guard_enabled
        )
        self.tube_gripper = TubeGripper(motorcontroller, config.tube_gripper)
        self.revolute = Revolute(motorcontroller, config.revolute)
        # On the same bus as the motors; None when the config leaves it off.
        self.laser = (
            CherryPickerLaser(motorcontroller, config.laser) if config.laser.enabled else None
        )
        self.slots = SlotContents(self.subassembly_manager, self.gantry.motion_lock)
        self.calibration = CherryPickerCalibration(
            self.gantry, self.laser, self.subassembly_manager, self.gantry.motion_lock
        )

    async def initialize(self) -> None:
        """Configure and home the gantry, then home the tube gripper. Run once after
        connecting, before any move."""
        with self.gantry.motion_lock.exclusive():
            await self.gantry.initialize()
            await self.tube_gripper.home()

    async def configure(self) -> None:
        """Write the gantry drives' settings without moving anything. The tube gripper and
        revolute have nothing to configure; home() must follow before any move."""
        with self.gantry.motion_lock.exclusive(motion=False):
            await self.gantry.configure()

    async def stop(self) -> None:
        """Stop the gantry. Not refused while moving: it is how a motion is cut short.

        The tube gripper and revolute are not sent a stop: on the tube gripper one was seen to
        leave the drive stuck "running", and stopping either is unverified on hardware.
        """
        await self.gantry.stop()

    def cleanup(self) -> None:
        """Release the gantry motors' background tasks, at shutdown."""
        self.gantry.cleanup()

    @property
    def is_moving(self) -> bool:
        """Whether a cherry picker motion is running (its own, or one on the gantry)."""
        return self.gantry.motion_lock.is_moving

    # Per-motor control

    async def read_motors(self) -> list[MotorReading]:
        """Every motor's position and whether its drive answered, for display. Each read is a
        single short try; a drive that does not answer reads as not connected. Reopens the bus
        first if pymodbus closed it after a run of unanswered reads."""
        if self._controller.client is None or self._controller.client.connected is not True:
            try:
                await self._controller.close()
                await self._controller.connect()
            except Exception as exc:
                LOG.warning("Cherry picker bus reconnect failed", exc_info=exc)
        return [await self._read_motor(name) for name in CherryPickerMotorName]

    async def read_laser(self) -> LaserReading | None:
        """The laser's distance now, for display: one short try with no retries, so a silent
        laser cannot hold the bus. None when it does not answer. Refused with LASER_NOT_FITTED
        when the config leaves the laser off."""
        if self.laser is None:
            raise CherryPickerRefusal(
                RefusalCode.LASER_NOT_FITTED, "The cherry picker laser is off in config"
            )
        try:
            return await self.laser.read(timeout_s=READ_TIMEOUT_S)
        except (CommunicationError, TimeoutError, OSError) as exc:
            LOG.debug("Cherry picker laser did not answer a read", exc_info=exc)
            return None

    async def _read_motor(self, name: CherryPickerMotorName) -> MotorReading:
        """One motor's reading; a failed read reports it not connected."""
        minimum, maximum = self.travel(name)
        unit = self.unit(name)
        position: float | None = None
        homed: bool | None = None
        connected = True
        try:
            if name in CherryPickerGantry.AXES:
                motor, _config = self.gantry.axis(name)
                homed = motor.is_homed()
                with bounded_transactions(READ_TIMEOUT_S):
                    position = await motor.get_position(strict=True)
            elif name is CherryPickerMotorName.TUBE_GRIPPER:
                homed = self.tube_gripper.is_homed
                pulses = await self.tube_gripper.drive.read_position(bounded=True)
                position = self.tube_gripper.percent_closed(pulses)
            else:
                position = await self.revolute.read_degrees(bounded=True)
        except (ModbusError, MotorError, OSError) as exc:
            LOG.debug("Cherry picker %s did not answer a position read", name, exc_info=exc)
            connected = False
            position = None
        return MotorReading(
            name=name,
            unit=unit,
            connected=connected,
            position=position,
            homed=homed,
            minimum=minimum,
            maximum=maximum,
        )

    def unhomed_motors(self) -> list[CherryPickerMotorName]:
        """The motors with a home that are not homed, in the order homing them one by one
        works: Z (homes upward), then Y and X (which need Z up), then the tube gripper (which
        needs Z up). Read from memory, so nothing goes out on the bus."""
        unhomed = [
            name
            for name in (CherryPickerMotorName.Z, CherryPickerMotorName.Y, CherryPickerMotorName.X)
            if not self.gantry.axis(name)[0].is_homed()
        ]
        if not self.tube_gripper.is_homed:
            unhomed.append(CherryPickerMotorName.TUBE_GRIPPER)
        return unhomed

    def unit(self, name: CherryPickerMotorName) -> MotorUnit:
        """The unit `name`'s position is set and read in."""
        if name in CherryPickerGantry.AXES:
            return MotorUnit.MM
        if name is CherryPickerMotorName.TUBE_GRIPPER:
            return MotorUnit.PERCENT
        return MotorUnit.DEGREES

    def travel(self, name: CherryPickerMotorName) -> tuple[float, float]:
        """The (minimum, maximum) position a move of `name` may target, in its unit."""
        if name in CherryPickerGantry.AXES:
            _motor, config = self.gantry.axis(name)
            return float(config.lower_lim), float(config.lim)
        if name is CherryPickerMotorName.TUBE_GRIPPER:
            return 0.0, 100.0
        return self.config.revolute.min_degrees, self.config.revolute.max_degrees

    async def move_motor(
        self, name: CherryPickerMotorName, position: float, *, z_guard: bool = True
    ) -> None:
        """Move one motor to `position` in its unit (see unit()). Refused with
        CherryPickerRefusal, before anything moves, while another cherry picker motion runs,
        for a target outside travel (never clamped), and as the gantry's own rules require.
        `z_guard` False drops the Z-up rule for this move only (see _guarded)."""
        with self.gantry.motion_lock.exclusive(), self._guarded(z_guard):
            await self._move_motor(name, position)

    async def jog_motor(
        self, name: CherryPickerMotorName, delta: float, *, z_guard: bool = True
    ) -> None:
        """Move one motor by `delta` in its unit from where it is now, with move_motor()'s
        refusals: a jog that would leave travel is refused, not shortened."""
        with self.gantry.motion_lock.exclusive(), self._guarded(z_guard):
            await self._move_motor(name, await self._current_position(name) + delta)

    def _guarded(self, z_guard: bool) -> contextlib.AbstractContextManager[None]:
        """The gantry's Z-up rule as `z_guard` asks for one command: kept when True, suspended
        for the command when False (the other rules, travel and homing, stay). For a caller
        holding the motion lock."""
        return contextlib.nullcontext() if z_guard else self.gantry.z_guard_suspended()

    async def _current_position(self, name: CherryPickerMotorName) -> float:
        """Where `name` is now, in its unit. Refuses an unhomed motor, whose position means
        nothing to move from."""
        if name in CherryPickerGantry.AXES:
            motor, _config = self.gantry.axis(name)
            if not motor.is_homed():
                raise CherryPickerRefusal(RefusalCode.NOT_HOMED, f"{name} is not homed")
            return await motor.get_position(strict=True)
        if name is CherryPickerMotorName.TUBE_GRIPPER:
            percent = self.tube_gripper.percent_closed(
                await self.tube_gripper.drive.read_position()
            )
            if percent is None:
                raise CherryPickerRefusal(RefusalCode.NOT_HOMED, f"{name} is not homed")
            return percent
        return await self.revolute.read_degrees()

    async def _move_motor(self, name: CherryPickerMotorName, position: float) -> None:
        """move_motor() for a caller holding the motion lock."""
        minimum, maximum = self.travel(name)
        if not (math.isfinite(position) and minimum <= position <= maximum):
            raise CherryPickerRefusal(
                RefusalCode.OUT_OF_RANGE,
                f"{name} target {position} is outside {minimum}-{maximum} {self.unit(name)}",
            )
        if name in CherryPickerGantry.AXES:
            await self.gantry.move_axis(name, position)
        elif name is CherryPickerMotorName.TUBE_GRIPPER:
            if not self.tube_gripper.is_homed:
                raise CherryPickerRefusal(RefusalCode.NOT_HOMED, f"{name} is not homed")
            await self.tube_gripper.move_to_percent(position)
        else:
            await self.revolute.rotate_to(position)

    async def home(self) -> None:
        """Home the gantry, then the tube gripper.

        The gantry goes first so Z is up before the jaws crash open and closed: lowered into a
        rack they could hit the neighbouring tubes. If the gantry fails, the gripper does not
        move. Homing the gripper drops anything it holds. The revolute has no home.
        """
        with self.gantry.motion_lock.exclusive():
            await self.gantry.home()
            await self.tube_gripper.home()

    @contextlib.asynccontextmanager
    async def clear_of_shelf(self) -> AsyncIterator[None]:
        """Bring the gantry to its home position, 0, the cherry picker's safe spot, and hold
        the motion lock until the block ends, so no cherry picker motion starts while the
        robot's tool reaches into the shelf below it. A gantry already at home is not moved:
        the robot's tool may stand at the shelf already (after a dock), where any cherry
        picker motion is refused (MotionLock.require_tool_clear). The tube gripper is left as
        it is: homing it would drop a held tube. Refused with BUSY while a cherry picker motion
        runs."""
        with self.gantry.motion_lock.exclusive(motion=False):
            if not await self._gantry_at_home():
                await self.gantry.move_home()
            yield

    async def _gantry_at_home(self) -> bool:
        """Whether X, Y and Z are all homed and stand at their home position, 0 (Z within
        Z_UP_TOLERANCE_MM, X and Y within XY_IN_PLACE_TOLERANCE_MM). Reads each axis once."""
        tolerances = (XY_IN_PLACE_TOLERANCE_MM, XY_IN_PLACE_TOLERANCE_MM, Z_UP_TOLERANCE_MM)
        for name, tolerance_mm in zip(CherryPickerGantry.AXES, tolerances, strict=True):
            motor, _config = self.gantry.axis(name)
            if not motor.is_homed() or abs(await motor.get_position(strict=True)) > tolerance_mm:
                return False
        return True

    def set_tool_clearance(self, check: Callable[[], None] | None) -> None:
        """Install `check`, run before every cherry picker motion and every gantry move: it
        raises CherryPickerRefusal (TOOL_AT_SHELF, TOOL_POSITION_UNKNOWN) while the robot's tool
        is in the way. Set by the robot, which knows where its tool is (see MotionLock)."""
        self.gantry.motion_lock.set_tool_clearance(check)

    async def home_motor(self, name: CherryPickerMotorName, *, z_guard: bool = True) -> None:
        """Home one motor. X or Y is refused unless Z is homed and up, Z unless X and Y stand
        still (the gantry's rules), and the tube gripper unless Z is homed and up: its jaws
        crash open and closed, and lowered into a rack they would hit the neighbouring tubes.
        Homing the gripper drops anything it holds. The revolute has no home and is refused.
        `z_guard` False drops the Z-up rule for this home only (see _guarded)."""
        with self.gantry.motion_lock.exclusive(), self._guarded(z_guard):
            if name in CherryPickerGantry.AXES:
                await self.gantry.home_axis(name)
            elif name is CherryPickerMotorName.TUBE_GRIPPER:
                await self.gantry.require_z_up()
                await self.tube_gripper.home()
            else:
                raise CherryPickerRefusal(RefusalCode.NO_HOME, f"{name} has no home")

    # Pick and place

    async def safe_move(
        self, x_mm: float | None = None, y_mm: float | None = None, z_mm: float | None = None
    ) -> None:
        """The gantry's safe_move (Z up, then X and Y, then Z down to `z_mm`; a target left
        None keeps that axis where it is), refused while any other cherry picker motion runs,
        the tube gripper's included."""
        with self.gantry.motion_lock.exclusive():
            await self.gantry.safe_move(x_mm, y_mm, z_mm)

    async def pick(
        self, x_mm: float | None = None, y_mm: float | None = None, z_mm: float | None = None
    ) -> None:
        """Pick the tube at (`x_mm`, `y_mm`), gripping it at depth `z_mm`. A target left None
        keeps that axis where it is (see CherryPickerGantry.safe_move): with none given, the
        jaws close where the gripper already is.

        Turns the revolute to Revolute.PICK_PLACE_DEGREES, opens the jaws fully, moves there
        with the gantry's safe_move (Z up, then X and Y, then down to `z_mm`), closes the jaws
        until they stall on the tube, then raises Z to SAFE_Z_MM, lifting the tube clear of
        the rack. Jaws that close on nothing stall at the closed stop and still count as a
        grip. A failed step stops the sequence where it is, so a failed grip leaves
        Z lowered.
        """
        with self.gantry.motion_lock.exclusive():
            await self._pick(x_mm, y_mm, z_mm)

    async def place(
        self, x_mm: float | None = None, y_mm: float | None = None, z_mm: float | None = None
    ) -> None:
        """Place the held tube at (`x_mm`, `y_mm`), releasing it at depth `z_mm`. A target left
        None keeps that axis where it is (see CherryPickerGantry.safe_move): with none given,
        the jaws open where the gripper already is.

        Turns the revolute to Revolute.PICK_PLACE_DEGREES, moves there with the gantry's
        safe_move, lets go of the tube (see _place), then raises Z to SAFE_Z_MM. Refused before
        anything moves unless the tube gripper is homed, since the release opens by its
        measured pulses per mm. A failed step stops the sequence where it is, so a failed
        release leaves Z lowered with the tube still held.
        """
        with self.gantry.motion_lock.exclusive():
            self._require_tube_gripper_homed()
            await self._place(x_mm, y_mm, z_mm)

    async def pick_tube(self, slot_id: int, well: str | None = None) -> str:
        """Pick the tube in `well` ("A1", "B4", ...) of the labware in slot `slot_id`, or with
        `well` None in the first well that holds one (SubassemblyManager.next_well, refused
        with LABWARE_EMPTY when none does), and return the well picked from. It is picked at
        its pick height (subassembly_manager.well_target with grip, the labware's
        tube_top_offset), with the jaws first opened to the labware's tube diameter, and the
        well is then marked empty in the labware's occupancy grid and the shelf saved. Refused
        before
        anything moves as well_target() does, with NOT_HOMED unless the tube gripper is homed
        (the open needs its measured travel), and with WELL_EMPTY when the grid marks the well
        empty; otherwise as pick() does. A pick that fails leaves the grid as it was."""
        if well is None:
            well = self.subassembly_manager.next_well(slot_id, occupied=True)
        x_mm, y_mm, z_mm = self.subassembly_manager.well_target(slot_id, well, grip=True)
        tube = self.subassembly_manager.labware_in(slot_id).tube
        with self.gantry.motion_lock.exclusive():
            self._require_tube_gripper_homed()
            self.slots.require_well(slot_id, well, occupied=True)
            open_pos = self.tube_gripper.calc_open_pos(tube.diameter)
            LOG.info(
                "Picking %s from slot %s at x=%.2f y=%.2f z=%.2f mm",
                well, slot_id, x_mm, y_mm, z_mm,
            )
            await self._pick(x_mm, y_mm, z_mm, open_pos=open_pos)
            self.subassembly_manager.set_well_occupied(slot_id, well, False)
        return well

    async def place_tube(self, slot_id: int, well: str | None = None) -> str:
        """Place the held tube in `well` ("A1", "B4", ...) of the labware in slot `slot_id`, or
        with `well` None in its first empty well (SubassemblyManager.next_well, refused with
        LABWARE_FULL when there is none), and return the well placed in. It is placed at
        its pick height (as pick_tube()), released as _place() does, and the well is then
        marked occupied in the labware's occupancy grid and the shelf saved. Refused before anything
        moves as well_target() does, and with WELL_OCCUPIED when the grid marks the well
        occupied; otherwise as place() does. A place that fails leaves the grid as it was."""
        if well is None:
            well = self.subassembly_manager.next_well(slot_id, occupied=False)
        x_mm, y_mm, z_mm = self.subassembly_manager.well_target(slot_id, well, grip=True)
        with self.gantry.motion_lock.exclusive():
            self._require_tube_gripper_homed()
            self.slots.require_well(slot_id, well, occupied=False)
            LOG.info(
                "Placing in %s of slot %s at x=%.2f y=%.2f z=%.2f mm",
                well, slot_id, x_mm, y_mm, z_mm,
            )
            await self._place(x_mm, y_mm, z_mm)
            self.subassembly_manager.set_well_occupied(slot_id, well, True)
        return well

    async def move_to_slot(self, slot_id: int) -> tuple[float, float]:
        """Move X and Y over slot `slot_id`'s origin (subassembly_manager.slot_origin) as a
        safe move that keeps Z's height: Z rises to SAFE_Z_MM, X and Y move, and Z returns to
        where it started (none of that when X and Y are already there). Returns that X, Y.
        The origin's Z is the shelf's frame, not a height to go to. Refused with UNKNOWN_SLOT
        before anything moves, and as safe_move() is (a target outside travel included)."""
        x_mm, y_mm, _z_mm = self.subassembly_manager.slot_origin(slot_id)
        LOG.info("Moving over slot %s origin at x=%.2f y=%.2f mm", slot_id, x_mm, y_mm)
        await self.safe_move(x_mm, y_mm)
        return x_mm, y_mm

    async def move_to_well(self, slot_id: int, well: str) -> tuple[float, float]:
        """Move X and Y over `well` of the labware in slot `slot_id`
        (subassembly_manager.well_target) as a safe move that keeps Z's height, as
        move_to_slot() does, and return that X, Y. Gripping is pick_tube()'s. Refused with
        UNKNOWN_SLOT, EMPTY_SLOT or UNKNOWN_WELL before anything moves, and as safe_move() is
        (a target outside travel included)."""
        x_mm, y_mm, _tube_top_z_mm = self.subassembly_manager.well_target(slot_id, well)
        LOG.info("Moving over slot %s well %s at x=%.2f y=%.2f mm", slot_id, well, x_mm, y_mm)
        await self.safe_move(x_mm, y_mm)
        return x_mm, y_mm

    async def cherry_pick(
        self, from_slot_id: int, from_well: str, to_slot_id: int, to_well: str
    ) -> None:
        """Move the tube in `from_well` of slot `from_slot_id` to `to_well` of slot
        `to_slot_id`: pick_tube, then place_tube, as one motion no other command can cut into.

        Both wells are checked (see SubassemblyManager.well_target), and the tube gripper must
        be homed (the place needs it; NOT_HOMED), before anything moves; the source must hold
        a tube (WELL_EMPTY) and the destination none (WELL_OCCUPIED), by the occupancy grids.
        Each well is worked at its pick height (as pick_tube()), and marked as its step ends:
        the source empty after the pick, the destination occupied after the place. A failed
        step stops the sequence where it is, as pick() and place() do; a failed place leaves
        the tube held and the source marked empty."""
        source = self.subassembly_manager.well_target(from_slot_id, from_well, grip=True)
        destination = self.subassembly_manager.well_target(to_slot_id, to_well, grip=True)
        # the tube in the source well is the one placed, so its diameter sets both opens
        tube = self.subassembly_manager.labware_in(from_slot_id).tube
        with self.gantry.motion_lock.exclusive():
            self._require_tube_gripper_homed()
            # after the homed check: the open position in percent needs the measured travel
            open_pos = self.tube_gripper.calc_open_pos(tube.diameter)
            LOG.info(
                "Cherry picking %s of slot %s to %s of slot %s",
                from_well, from_slot_id, to_well, to_slot_id,
            )
            self.slots.require_well(from_slot_id, from_well, occupied=True)
            self.slots.require_well(to_slot_id, to_well, occupied=False)
            await self._pick(*source, open_pos=open_pos)
            self.subassembly_manager.set_well_occupied(from_slot_id, from_well, False)
            await self._place(*destination)
            self.subassembly_manager.set_well_occupied(to_slot_id, to_well, True)

    async def _pick(
        self,
        x_mm: float | None,
        y_mm: float | None,
        z_mm: float | None,
        open_pos: float = 0.0,
        finish_z_mm: float = SAFE_Z_MM,
    ) -> None:
        """pick()'s moves, for a caller already holding the motion lock: the revolute turns to
        Revolute.PICK_PLACE_DEGREES first, the jaws open to `open_pos` percent closed, and
        after the grip Z goes to `finish_z_mm`."""
        await self._move_motor(CherryPickerMotorName.REVOLUTE, Revolute.PICK_PLACE_DEGREES)
        await self.tube_gripper.open_to(open_pos)
        await self.gantry.safe_move(x_mm, y_mm, z_mm)
        await self.tube_gripper.grip()
        await self.gantry.move_z(finish_z_mm)

    async def _place(
        self,
        x_mm: float | None,
        y_mm: float | None,
        z_mm: float | None,
        finish_z_mm: float = SAFE_Z_MM,
    ) -> None:
        """place()'s moves, for a caller already holding the motion lock that has checked the
        tube gripper is homed: the revolute turns to Revolute.PICK_PLACE_DEGREES first, the
        jaws let go of the tube by opening a little from where they gripped it
        (TubeGripper.release, not an absolute opening: after a grip, position 0 is the tube),
        and Z ends at `finish_z_mm`."""
        await self._move_motor(CherryPickerMotorName.REVOLUTE, Revolute.PICK_PLACE_DEGREES)
        await self.gantry.safe_move(x_mm, y_mm, z_mm)
        await self.tube_gripper.release()
        await self.gantry.move_z(finish_z_mm)

    def _require_tube_gripper_homed(self) -> None:
        """Refuse with NOT_HOMED unless the tube gripper is homed: opening it is a move to its
        measured fully-open position."""
        if not self.tube_gripper.is_homed:
            raise CherryPickerRefusal(
                RefusalCode.NOT_HOMED, f"{CherryPickerMotorName.TUBE_GRIPPER} is not homed"
            )

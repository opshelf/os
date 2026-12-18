"""The cherry picker: picks tubes out of racks and places them in other racks.

It owns the gantry (X, Y, Z), the tube gripper and the revolute, and the rules that involve
more than one of them.
"""

import contextlib
import logging
import math
from collections.abc import Iterator

from hardware.controller import SharedModbusController, bounded_transactions
from hardware.curtain import MotionSafetyInterlock
from hardware.exceptions import ModbusError, MotorError

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.gantry import CherryPickerGantry
from openshelf_os.cherry_picker.models import (
    CherryPickerConfig,
    CherryPickerMotorName,
    MotorReading,
    MotorUnit,
    RefusalCode,
)
from openshelf_os.cherry_picker.revolute import Revolute
from openshelf_os.cherry_picker.tube_gripper import TubeGripper
from openshelf_os.exceptions import ConfigError

LOG = logging.getLogger(__name__)

# A status read is one try with this timeout, so a silent drive cannot hold the bus.
READ_TIMEOUT_S = 0.3
GANTRY_AXES = (CherryPickerMotorName.X, CherryPickerMotorName.Y, CherryPickerMotorName.Z)


class CherryPicker:
    """The whole cherry picker: `gantry`, `tube_gripper` and `revolute`, and the rules between
    them. One of its own motions runs at a time."""

    def __init__(
        self,
        motorcontroller: SharedModbusController,
        config: CherryPickerConfig,
        safety: MotionSafetyInterlock | None = None,
    ) -> None:
        """Build every motor from `config` (robot.cherry_picker in config.json). Nothing is sent
        to the drives: call initialize() before the first move. Raises ConfigError if the
        config has the cherry picker disabled. `safety` is passed on to the gantry motors."""
        if not config.enabled:
            raise ConfigError("The cherry picker is disabled in config")
        self.config = config
        self._controller = motorcontroller
        self.gantry = CherryPickerGantry(
            motorcontroller, config.motors, safety, z_guard_enabled=config.z_guard_enabled
        )
        self.tube_gripper = TubeGripper(motorcontroller, config.tube_gripper)
        self.revolute = Revolute(motorcontroller, config.revolute)
        self._is_in_motion = False

    async def initialize(self) -> None:
        """Configure and home the gantry, then home the tube gripper. Run once after
        connecting, before any move."""
        with self._exclusive_motion():
            await self.gantry.initialize()
            await self.tube_gripper.home()

    async def configure(self) -> None:
        """Write the gantry drives' settings without moving anything. The tube gripper and
        revolute have nothing to configure; home() must follow before any move."""
        with self._exclusive_motion():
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
        return self._is_in_motion or self.gantry._is_in_motion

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

    async def _read_motor(self, name: CherryPickerMotorName) -> MotorReading:
        """One motor's reading; a failed read reports it not connected."""
        minimum, maximum = self.travel(name)
        unit = self.unit(name)
        position: float | None = None
        homed: bool | None = None
        connected = True
        try:
            if name in GANTRY_AXES:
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

    def unit(self, name: CherryPickerMotorName) -> MotorUnit:
        """The unit `name`'s position is set and read in."""
        if name in GANTRY_AXES:
            return MotorUnit.MM
        if name is CherryPickerMotorName.TUBE_GRIPPER:
            return MotorUnit.PERCENT
        return MotorUnit.DEGREES

    def travel(self, name: CherryPickerMotorName) -> tuple[float, float]:
        """The (minimum, maximum) position a move of `name` may target, in its unit."""
        if name in GANTRY_AXES:
            _motor, config = self.gantry.axis(name)
            return float(config.lower_lim), float(config.lim)
        if name is CherryPickerMotorName.TUBE_GRIPPER:
            return 0.0, 100.0
        return self.config.revolute.min_degrees, self.config.revolute.max_degrees

    async def move_motor(self, name: CherryPickerMotorName, position: float) -> None:
        """Move one motor to `position` in its unit (see unit()). Refused with
        CherryPickerRefusal, before anything moves, while another cherry picker motion runs,
        for a target outside travel (never clamped), and as the gantry's own rules require."""
        with self._exclusive_motion():
            await self._move_motor(name, position)

    async def jog_motor(self, name: CherryPickerMotorName, delta: float) -> None:
        """Move one motor by `delta` in its unit from where it is now, with move_motor()'s
        refusals: a jog that would leave travel is refused, not shortened."""
        with self._exclusive_motion():
            await self._move_motor(name, await self._current_position(name) + delta)

    async def _current_position(self, name: CherryPickerMotorName) -> float:
        """Where `name` is now, in its unit. Refuses an unhomed motor, whose position means
        nothing to move from."""
        if name in GANTRY_AXES:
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
        """move_motor() for a caller holding _exclusive_motion."""
        minimum, maximum = self.travel(name)
        if not (math.isfinite(position) and minimum <= position <= maximum):
            raise CherryPickerRefusal(
                RefusalCode.OUT_OF_RANGE,
                f"{name} target {position} is outside {minimum}-{maximum} {self.unit(name)}",
            )
        if name in GANTRY_AXES:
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
        with self._exclusive_motion():
            await self.gantry.home()
            await self.tube_gripper.home()

    async def home_motor(self, name: CherryPickerMotorName) -> None:
        """Home one motor. X or Y is refused unless Z is homed and up, Z unless X and Y stand
        still (the gantry's rules), and the tube gripper unless Z is homed and up: its jaws
        crash open and closed, and lowered into a rack they would hit the neighbouring tubes.
        Homing the gripper drops anything it holds. The revolute has no home and is refused."""
        with self._exclusive_motion():
            if name in GANTRY_AXES:
                await self.gantry.home_axis(name)
            elif name is CherryPickerMotorName.TUBE_GRIPPER:
                await self.gantry.require_z_up()
                await self.tube_gripper.home()
            else:
                raise CherryPickerRefusal(RefusalCode.NO_HOME, f"{name} has no home")

    @contextlib.contextmanager
    def _exclusive_motion(self) -> Iterator[None]:
        """Refuse a cherry picker motion while another runs, rather than queue it."""
        if self.is_moving:
            raise CherryPickerRefusal(RefusalCode.BUSY, "The cherry picker is already moving")
        self._is_in_motion = True
        try:
            yield
        finally:
            self._is_in_motion = False

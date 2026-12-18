"""The cherry picker's gantry: the X, Y and Z axes that carry the tube gripper over the racks."""

import asyncio
import contextlib
import logging
from collections.abc import Iterator, Sequence

from hardware.controller import SharedModbusController
from hardware.curtain import MotionSafetyInterlock
from hardware.motors.motor import Motor, MotorStatus

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorConfig,
    CherryPickerMotorName,
    RefusalCode,
)
from openshelf_os.exceptions import ConfigError

LOG = logging.getLogger(__name__)

# How far from its home position Z may read and still count as up.
Z_UP_TOLERANCE_MM = 1.0
AXES = (CherryPickerMotorName.X, CherryPickerMotorName.Y, CherryPickerMotorName.Z)


class CherryPickerGantry:
    """X and Y carry the gripper over the deck; Z lowers it into a rack.

    The gantry keeps them from colliding with the racks: X and Y only move while Z is homed
    and up, Z only moves while X and Y stand still, and one motion runs at a time. The rules
    are motion guards on the motors themselves, so they also hold for a direct call such as
    `gantry.x.move_to_position()`.
    """

    def __init__(
        self,
        motorcontroller: SharedModbusController,
        motors: Sequence[CherryPickerMotorConfig],
        safety: MotionSafetyInterlock | None = None,
        *,
        z_guard_enabled: bool = True,
    ) -> None:
        """Create the X, Y and Z motors from `motors` and install their motion guards.

        Nothing is sent to the drives: call initialize() before the first move. Raises
        ConfigError if any of the three axes is missing from `motors` or disabled. `safety`
        is passed on to each Motor. `z_guard_enabled` False drops the Z-up rule (see
        require_z_up); the other rules stay.
        """
        self._z_guard_enabled = z_guard_enabled
        if not z_guard_enabled:
            LOG.warning("Cherry picker Z guard disabled: X and Y may move with Z lowered")
        configs = {config.motor_name: config for config in motors if config.enabled}
        missing = [name.value for name in AXES if name not in configs]
        if missing:
            raise ConfigError(
                f"Cherry picker motors missing or disabled: {', '.join(missing)}"
            )

        self._x_config = configs[CherryPickerMotorName.X]
        self._y_config = configs[CherryPickerMotorName.Y]
        self._z_config = configs[CherryPickerMotorName.Z]
        self.x = Motor(motorcontroller, self._x_config, safety)
        self.y = Motor(motorcontroller, self._y_config, safety)
        # Raises and lowers the gripper; 0 is fully up.
        self.z = Motor(motorcontroller, self._z_config, safety)

        # On the motors, so moving or homing an axis directly is refused as well.
        self.x.set_motion_guard(self.require_z_up)
        self.y.set_motion_guard(self.require_z_up)
        self.z.set_motion_guard(self._require_z_may_move)
        self._is_in_motion = False

    async def initialize(self) -> None:
        """Write every drive's settings, then home. Run once after connecting, before any move.

        All three drives are configured before anything moves, so one that does not answer
        leaves the gantry where it stands.
        """
        with self._exclusive_motion():
            await self._configure()
            await self._home()

    async def configure(self) -> None:
        """Write every drive's settings without moving anything. Run after connecting; home()
        must follow before any move."""
        with self._exclusive_motion():
            await self._configure()

    async def _configure(self) -> None:
        """Configure Z, Y, X in turn, stopping at the first failure. The caller holds
        _exclusive_motion."""
        for motor in (self.z, self.y, self.x):
            await motor.configure()

    async def stop(self) -> None:
        """Stop all three axes, whatever is running. Not refused while moving: it is how a
        motion is cut short. Every axis gets the stop even if one fails; the first failure is
        raised afterwards."""
        failures: list[Exception] = []
        for motor in (self.z, self.y, self.x):
            try:
                await motor.stop()
            except Exception as exc:  # noqa: BLE001 - the other axes must still be stopped
                failures.append(exc)
        if failures:
            raise failures[0]

    def cleanup(self) -> None:
        """Release the motors' background tasks, at shutdown."""
        for motor in (self.z, self.y, self.x):
            motor.cleanup()

    async def home(self) -> None:
        """Home Z first so the gripper is clear of the racks, then Y and X.

        Z homes by moving up, so it is safe from anywhere. If it fails, X and Y never move.
        """
        with self._exclusive_motion():
            await self._home()

    async def _home(self) -> None:
        """Home Z, Y, X in turn, stopping at the first failure. The caller holds
        _exclusive_motion."""
        await self.z.home()
        await self.y.home()
        await self.x.home()

    async def home_axis(self, name: CherryPickerMotorName) -> None:
        """Home one axis. The motors' own guards keep the order safe: X or Y is refused unless
        Z is homed and up, and Z (which homes upward) unless X and Y stand still."""
        motor, _config = self.axis(name)
        with self._exclusive_motion():
            await motor.home()

    async def move_xy(self, x_mm: float, y_mm: float) -> None:
        """Move X and Y together and wait for both; if one fails, the other is stopped.

        Refused before anything moves unless every axis is homed, Z is up and both targets are
        within travel. Motor would clamp a target out of range, which here means the wrong well.
        """
        with self._exclusive_motion():
            self._require_homed_and_in_range(self.x, self._x_config, x_mm)
            self._require_homed_and_in_range(self.y, self._y_config, y_mm)
            await self.require_z_up()

            try:
                async with asyncio.TaskGroup() as moves:
                    moves.create_task(self.x.move_to_position(x_mm))
                    moves.create_task(self.y.move_to_position(y_mm))
            except ExceptionGroup as group:
                # Callers handle motor errors, not exception groups.
                raise group.exceptions[0] from group

    async def move_axis(self, name: CherryPickerMotorName, target_mm: float) -> None:
        """Move one axis to `target_mm`, with the same refusals as move_xy() for X and Y and
        move_z() for Z. The other axes stay where they are."""
        if name is CherryPickerMotorName.Z:
            await self.move_z(target_mm)
            return
        motor, config = self.axis(name)
        with self._exclusive_motion():
            self._require_homed_and_in_range(motor, config, target_mm)
            await self.require_z_up()
            await motor.move_to_position(target_mm)

    def axis(self, name: CherryPickerMotorName) -> tuple[Motor, CherryPickerMotorConfig]:
        """The motor and config of gantry axis `name`. Raises KeyError for any other motor."""
        axes = {
            CherryPickerMotorName.X: (self.x, self._x_config),
            CherryPickerMotorName.Y: (self.y, self._y_config),
            CherryPickerMotorName.Z: (self.z, self._z_config),
        }
        return axes[name]

    async def move_z(self, z_mm: float) -> None:
        """Move the gripper to `z_mm` below its home position; 0 raises it fully.

        Refused unless Z is homed, the target is within travel, and X and Y are standing still.
        """
        with self._exclusive_motion():
            self._require_homed_and_in_range(self.z, self._z_config, z_mm)
            await self.z.move_to_position(z_mm)

    @contextlib.contextmanager
    def _exclusive_motion(self) -> Iterator[None]:
        """Refuse a motion while another runs. Queueing it instead would let a Z move that was
        waiting on a failed X/Y move lower the gripper in the wrong place."""
        if self._is_in_motion:
            raise CherryPickerRefusal(RefusalCode.BUSY, "The cherry picker gantry is already moving")
        self._is_in_motion = True
        try:
            yield
        finally:
            self._is_in_motion = False

    def _require_homed_and_in_range(
        self, motor: Motor, config: CherryPickerMotorConfig, target_mm: float
    ) -> None:
        """Refuse a move of `motor` unless it is homed and `target_mm` is within its configured
        travel (a NaN target is refused too). Raises CherryPickerRefusal."""
        if not motor.is_homed():
            raise CherryPickerRefusal(RefusalCode.NOT_HOMED, f"{config.motor_name} is not homed")
        if not config.lower_lim <= target_mm <= config.lim:
            raise CherryPickerRefusal(
                RefusalCode.OUT_OF_RANGE,
                f"{config.motor_name} target {target_mm} mm is outside "
                f"{config.lower_lim}-{config.lim} mm"
            )

    async def require_z_up(self, _target_mm: float | None = None) -> None:
        """Raise CherryPickerRefusal unless Z is homed, standing still and up: the gripper hangs
        into the racks otherwise. X and Y's motion guard (hence the unused target), and the
        check for any other motor that must not run with the gripper lowered. Passes without
        checking when the config disables the Z guard."""
        if not self._z_guard_enabled:
            return
        if not self.z.is_homed():
            raise CherryPickerRefusal(
                RefusalCode.NOT_HOMED, "Z is not homed; home it before moving X or Y"
            )
        if self.z._status is MotorStatus.MOVING:
            raise CherryPickerRefusal(
                RefusalCode.AXIS_MOVING, "Z is moving; wait for it before moving X or Y"
            )
        z_mm = await self.z.get_position(strict=True)
        if abs(z_mm) > Z_UP_TOLERANCE_MM:
            raise CherryPickerRefusal(
                RefusalCode.Z_NOT_UP,
                f"Z is at {z_mm:.2f} mm, not up; raise it before moving X or Y",
            )

    async def _require_z_may_move(self, target_mm: float | None) -> None:
        """Z motion guard: X and Y stand still, and a move to a position needs Z homed."""
        if MotorStatus.MOVING in (self.x._status, self.y._status):
            raise CherryPickerRefusal(
                RefusalCode.AXIS_MOVING, "X or Y is moving; wait for it before moving Z"
            )
        if target_mm is not None and not self.z.is_homed():
            raise CherryPickerRefusal(
                RefusalCode.NOT_HOMED, "Z is not homed; home it before moving it"
            )

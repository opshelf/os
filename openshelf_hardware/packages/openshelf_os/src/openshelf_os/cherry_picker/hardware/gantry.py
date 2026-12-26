"""The cherry picker's gantry: the X, Y and Z axes that carry the tube gripper over the racks."""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING

from hardware.controller import SharedModbusController
from hardware.curtain import MotionSafetyInterlock
from hardware.motors.motor import Motor, MotorStatus

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorConfig,
    CherryPickerMotorName,
    LaserSweep,
    RefusalCode,
)
from openshelf_os.exceptions import ConfigError

if TYPE_CHECKING:
    from openshelf_os.cherry_picker.calibration.sweep import DepthReader

LOG = logging.getLogger(__name__)

# Where Z travels while X and Y move: just below its home switch, the only height the Z-up rule
# lets them move at. Not 0: a move to 0 ends on the switch, which can stop Z a few hundredths
# short and stall it (lb4a-3, 2026-12-23).
SAFE_Z_MM = 1.0
# How far from its home position Z may read and still count as up. Above SAFE_Z_MM with room for
# Z to settle past it: lb4a-3 read 1.00x mm after a move to SAFE_Z_MM and refused every X and Y
# move when the two were equal.
Z_UP_TOLERANCE_MM = SAFE_Z_MM + 0.5
# How close X or Y must already be to a safe_move target to count as there, needing no move
# (and so no trip up to SAFE_Z_MM). It must cover where the axes stop for a target: on lb4a-3
# X stopped 0.06 mm and Y up to 0.17 mm from it, so a tighter one sends a pick over the well
# the gripper already stands above up to SAFE_Z_MM and back, and the repeat lands no closer.
XY_IN_PLACE_TOLERANCE_MM = 0.25
# How fast a laser sweep flies when the caller does not say: slow enough that the bus reads a
# sample every few tenths of a mm, fast enough that 600 mm of X fits the per-line cap.
SWEEP_FEED_MM_S = 10.0



class MotionLock:
    """The cherry picker's one-motion-at-a-time rule, held by every whole-cherry-picker motion
    (a pick, a calibration step, a slot edit): a second one is refused, not queued. The
    gantry's own motions count as running too, but take the gantry's inner lock
    (CherryPickerGantry._exclusive_motion) rather than this one, since a cherry picker motion
    holding this lock moves the gantry inside it."""

    def __init__(self, gantry: "CherryPickerGantry") -> None:
        """Watch `gantry`'s own motions as well as those taken through this lock."""
        self._gantry = gantry
        self._held = False
        # Raises CherryPickerRefusal while the robot's tool is in the cherry picker's way; set
        # by the robot that owns both (set_tool_clearance).
        self._tool_clearance: Callable[[], None] | None = None

    def set_tool_clearance(self, check: Callable[[], None] | None) -> None:
        """Install `check`, run before every cherry picker motion: it raises CherryPickerRefusal
        to refuse one while the robot's tool is in the way. None removes it."""
        self._tool_clearance = check

    def require_tool_clear(self) -> None:
        """Refuse with the installed check's CherryPickerRefusal while the robot's tool is in
        the cherry picker's way; nothing without a check."""
        if self._tool_clearance is not None:
            self._tool_clearance()

    @property
    def is_moving(self) -> bool:
        """Whether a cherry picker motion is running (one holding this lock, or one on the
        gantry)."""
        return self._held or self._gantry._is_in_motion

    @contextlib.contextmanager
    def exclusive(self, *, motion: bool = True) -> Iterator[None]:
        """Hold the lock for the block. Refused with BUSY while a cherry picker motion runs,
        and for a `motion` (anything but a read or a saved edit) while the robot's tool is in
        the way (require_tool_clear), so a pick is refused before it starts rather than
        halfway. The motors check the tool again before each of their moves."""
        if self.is_moving:
            raise CherryPickerRefusal(RefusalCode.BUSY, "The cherry picker is already moving")
        if motion:
            self.require_tool_clear()
        self._held = True
        try:
            yield
        finally:
            self._held = False


class CherryPickerGantry:
    """X and Y carry the gripper over the deck; Z lowers it into a rack.

    The gantry keeps them from colliding with the racks: X and Y only move while Z is homed
    and up, Z only moves while X and Y stand still, and one motion runs at a time. The rules
    are motion guards on the motors themselves, so they also hold for a direct call such as
    `gantry.x.move_to_position()`.
    """

    # the gantry's motors, in X, Y, Z order
    AXES = (CherryPickerMotorName.X, CherryPickerMotorName.Y, CherryPickerMotorName.Z)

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
        # Set only for the one command inside z_guard_suspended().
        self._z_guard_suspended = False
        if not z_guard_enabled:
            LOG.warning("Cherry picker Z guard disabled: X and Y may move with Z lowered")
        configs = {config.motor_name: config for config in motors if config.enabled}
        missing = [name.value for name in self.AXES if name not in configs]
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

        self._is_in_motion = False
        # The whole cherry picker's motion lock, shared by every part of it (see MotionLock).
        self.motion_lock = MotionLock(self)
        # On the motors, so moving or homing an axis directly is refused as well, and every
        # move of a longer motion (a pick) checks the robot's tool again.
        self.x.set_motion_guard(self._xy_motion_guard)
        self.y.set_motion_guard(self._xy_motion_guard)
        self.z.set_motion_guard(self._z_motion_guard)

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

    async def move_home(self) -> None:
        """Bring the gantry to 0, its home position: a safe_move (Z up to SAFE_Z_MM, then X and
        Y to 0) when X, Y and Z are all homed, since their positions can then be trusted; a
        full home otherwise, which needs no position (Z homes upward first, then Y and X)."""
        if all(motor.is_homed() for motor in (self.x, self.y, self.z)):
            await self.safe_move(0.0, 0.0, SAFE_Z_MM)
        else:
            await self.home()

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
            await self._move_xy(x_mm, y_mm)

    async def _move_xy(self, x_mm: float | None, y_mm: float | None) -> None:
        """move_xy() for a caller holding _exclusive_motion that has checked both targets. An
        axis whose target is None is not commanded."""
        await self.require_z_up()
        try:
            async with asyncio.TaskGroup() as moves:
                if x_mm is not None:
                    moves.create_task(self.x.move_to_position(x_mm))
                if y_mm is not None:
                    moves.create_task(self.y.move_to_position(y_mm))
        except ExceptionGroup as group:
            # Callers handle motor errors, not exception groups.
            raise group.exceptions[0] from group

    async def safe_move(
        self, x_mm: float | None = None, y_mm: float | None = None, z_mm: float | None = None
    ) -> None:
        """Raise Z to SAFE_Z_MM, move X and Y to (`x_mm`, `y_mm`), then lower Z to `z_mm`.

        A target left None keeps that axis where it is: X or Y is not commanded, and Z ends
        where it started. An X or Y already within XY_IN_PLACE_TOLERANCE_MM of its target is
        treated the same way. Z still rises for an X or Y move, since they only move with Z
        up, and comes back down. With neither X nor Y to move, Z goes straight to `z_mm`
        (a pick or place over the well the gripper is already above); with no target at all,
        nothing moves.

        Every axis must be homed and every given target within travel, checked before
        anything moves, so a bad Z target cannot leave the gripper parked over the wrong spot.
        A failed step stops the sequence where it is.
        """
        with self._exclusive_motion():
            for motor, config, target in (
                (self.x, self._x_config, x_mm),
                (self.y, self._y_config, y_mm),
                (self.z, self._z_config, z_mm),
            ):
                if target is None:
                    self._require_homed(motor, config)
                else:
                    self._require_homed_and_in_range(motor, config, target)
            x_mm = await self._xy_target_to_move(self.x, x_mm)
            y_mm = await self._xy_target_to_move(self.y, y_mm)
            if x_mm is None and y_mm is None:
                if z_mm is not None:
                    await self.z.move_to_position(z_mm)
                return
            final_z_mm = z_mm if z_mm is not None else await self.z.get_position(strict=True)
            await self.z.move_to_position(SAFE_Z_MM)
            await self._move_xy(x_mm, y_mm)
            await self.z.move_to_position(final_z_mm)

    @staticmethod
    async def _xy_target_to_move(motor: Motor, target_mm: float | None) -> float | None:
        """`target_mm` for X or Y `motor`, or None when there is nothing to move: no target,
        or the axis already within XY_IN_PLACE_TOLERANCE_MM of it."""
        if target_mm is None:
            return None
        position_mm = await motor.get_position(strict=True)
        return None if abs(position_mm - target_mm) <= XY_IN_PLACE_TOLERANCE_MM else target_mm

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

    async def xyz_position(self) -> tuple[float, float, float]:
        """The gantry's X, Y, Z now, in mm. Refuses NOT_HOMED for an unhomed axis, before any
        position is read: an unhomed axis's position means nothing."""
        for name in self.AXES:
            self._require_homed(*self.axis(name))
        x_mm, y_mm, z_mm = [await self.axis(name)[0].get_position(strict=True) for name in self.AXES]
        return x_mm, y_mm, z_mm

    async def sweep(
        self,
        axis: CherryPickerMotorName,
        start_mm: float,
        end_mm: float,
        fixed_mm: float,
        read_depth: "DepthReader",
        *,
        feed_mm_s: float = SWEEP_FEED_MM_S,
        capture_latency_s: float | None = None,
    ) -> LaserSweep:
        """Fly `axis` (X or Y) from `start_mm` to `end_mm` at `feed_mm_s`, the other of X and Y
        held at `fixed_mm`, reading the laser through `read_depth` all the way (see sweep.py).

        Z first rises to SAFE_Z_MM. The axis then moves a lead-in before `start_mm`, so it is at
        feed by then, and flies a lead-out past `end_mm`, both kept inside its travel. A sweep
        that finishes homes the gantry (Z, Y, X) before returning. `capture_latency_s` is how
        late an encoder read lags the laser reading before it; None takes the LB4A's, not yet
        measured here.

        Refused before anything moves unless every axis is homed and the start, end and fixed
        positions are within travel; with SWEEP_TOO_LONG when the sweep would take too long at
        that feed; and with BUSY while another motion runs. A sweep that fails or is stopped
        part-way stops the axis and raises without homing: a stop must leave the gantry
        still."""
        # Here, not at the top: flying.py imports the LB4A robot, which imports this module.
        from openshelf_os.cherry_picker.calibration import sweep as flying

        if axis not in (CherryPickerMotorName.X, CherryPickerMotorName.Y):
            raise ValueError(f"A laser sweep flies X or Y, not {axis}")
        hold_axis = (
            CherryPickerMotorName.Y if axis is CherryPickerMotorName.X else CherryPickerMotorName.X
        )
        motor, config = self.axis(axis)
        if capture_latency_s is None:
            capture_latency_s = flying.DEFAULT_CAPTURE_LATENCY_S
        with self._exclusive_motion():
            self._require_homed_and_in_range(motor, config, start_mm)
            self._require_homed_and_in_range(motor, config, end_mm)
            self._require_homed_and_in_range(*self.axis(hold_axis), fixed_mm)
            self._require_homed(self.z, self._z_config)
            rpm, plan = flying.plan_sweep(
                motor, axis, start_mm, end_mm, feed_mm_s, capture_latency_s
            )
            await self.z.move_to_position(SAFE_Z_MM)
            if axis is CherryPickerMotorName.X:
                await self._move_xy(plan.motion_start_mm, fixed_mm)
            else:
                await self._move_xy(fixed_mm, plan.motion_start_mm)
            started_at = time.monotonic()
            samples, dropped, failed = await flying.fly(
                motor, read_depth, plan, axis=axis, start_mm=start_mm, fixed_mm=fixed_mm,
                rpm=rpm, capture_latency_s=capture_latency_s,
            )
            duration_s = time.monotonic() - started_at
            await self._home()
        LOG.info(
            "%s sweep %.1f-%.1f mm at %s %.1f mm: %d samples, %d dropped, %d failed reads",
            axis, start_mm, end_mm, hold_axis, fixed_mm, len(samples), dropped, failed,
        )
        return LaserSweep(
            axis=axis,
            fixed_mm=fixed_mm,
            start_mm=start_mm,
            end_mm=end_mm,
            rpm=rpm,
            capture_latency_s=capture_latency_s,
            samples=samples,
            dropped_slow_reads=dropped,
            failed_reads=failed,
            duration_s=duration_s,
        )

    async def move_z(self, z_mm: float) -> None:
        """Move the gripper to `z_mm` below its home position; 0 raises it fully.

        Refused unless Z is homed, the target is within travel, and X and Y are standing still.
        """
        with self._exclusive_motion():
            self._require_homed_and_in_range(self.z, self._z_config, z_mm)
            await self.z.move_to_position(z_mm)

    @contextlib.contextmanager
    def _exclusive_motion(self) -> Iterator[None]:
        """Refuse a motion while another runs, or while the robot's tool is in the way. Queueing
        it instead would let a Z move that was waiting on a failed X/Y move lower the gripper in
        the wrong place."""
        if self._is_in_motion:
            raise CherryPickerRefusal(RefusalCode.BUSY, "The cherry picker gantry is already moving")
        self.motion_lock.require_tool_clear()
        self._is_in_motion = True
        try:
            yield
        finally:
            self._is_in_motion = False

    def _require_homed(self, motor: Motor, config: CherryPickerMotorConfig) -> None:
        """Refuse unless `motor` is homed: its position means nothing otherwise. Raises
        CherryPickerRefusal."""
        if not motor.is_homed():
            raise CherryPickerRefusal(RefusalCode.NOT_HOMED, f"{config.motor_name} is not homed")

    def _require_homed_and_in_range(
        self, motor: Motor, config: CherryPickerMotorConfig, target_mm: float
    ) -> None:
        """Refuse a move of `motor` unless it is homed and `target_mm` is within its configured
        travel (a NaN target is refused too). Raises CherryPickerRefusal."""
        self._require_homed(motor, config)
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
        checking when the config disables the Z guard, or inside z_guard_suspended()."""
        if not self._z_guard_enabled or self._z_guard_suspended:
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

    @contextlib.contextmanager
    def z_guard_suspended(self) -> Iterator[None]:
        """Drop the Z-up rule (require_z_up) for the command run inside, then restore it: X and
        Y may then move, and the tube gripper home, with Z lowered. For a caller holding the
        cherry picker's motion lock, so no other command runs unguarded meanwhile."""
        LOG.warning(
            "Cherry picker Z guard suspended for one command: X and Y may move with Z lowered"
        )
        self._z_guard_suspended = True
        try:
            yield
        finally:
            self._z_guard_suspended = False

    async def _xy_motion_guard(self, target_mm: float | None) -> None:
        """X and Y's motion guard: the robot's tool out of the way, and Z up (require_z_up)."""
        self.motion_lock.require_tool_clear()
        await self.require_z_up(target_mm)

    async def _z_motion_guard(self, target_mm: float | None) -> None:
        """Z's motion guard: the robot's tool out of the way, and _require_z_may_move."""
        self.motion_lock.require_tool_clear()
        await self._require_z_may_move(target_mm)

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

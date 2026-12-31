import asyncio
import contextlib
import contextvars
import functools
from dataclasses import dataclass
import logging
import math
import time

import openshelf_os.common as c

from enum import Enum
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Optional,
    List,
    Any,
    Awaitable,
    Callable,
    Collection,
    Sequence,
)
from openshelf_os.common import Motor as MotorConfig
from hardware.controller import SharedModbusController as Controller
from hardware.exceptions import HardwareError
from hardware.laser import LaserSensor
from hardware.motor import (
    Motor,
    MotorStatus,
    MOTOR_WAIT_TIMEOUT,
    TERMINAL_MOTOR_STATUSES,
    SETTLED_ON_TARGET_TOLERANCE_MM,
)
from hardware.servo import GripState, Servo
from openshelf_os.common import load_config_file
from openshelf_os.config.motor_models import MotorName, RotateLoc, RotatePosition, XRotation
from openshelf_os.grip_telemetry import GripEvent, safe_open_fields, tray_clear_fields
from openshelf_os.motion_invariants import (
    AXIS_MOVED_UNEXPECTEDLY_CODE,
    CARRY_READ_TIMEOUT_S,
    CarryGuard,
    TripLatch,
    report_invariant,
)
from openshelf_os.exceptions import (
    MotorError,
    ConfigError,
    GripperError,
    GripVerificationError,
    MotionInvariantError,
    MovementError,
    MotorWaitTimeoutError,
    RotationClearanceError,
    YAxisClearanceError,
    FridgeSafetyError,
    GRIP_DROPPED_CODE,
    GRIP_PICK_FAILED_CODE,
    GRIP_RELEASE_FAILED_CODE,
    TRAY_LEFT_ON_TOOL_CODE,
)

if TYPE_CHECKING:
    from openshelf_os.fridge import DemoFridge


GANTRY_WAIT_TIMEOUT = MOTOR_WAIT_TIMEOUT * 2
GANTRY_OUTER_TIMEOUT = 120.0
# Upper bound on the post-place camera check (settle, frame waits and a confirming second look).
TRAY_CLEAR_CHECK_TIMEOUT_S = 15.0
# X may move only while the tool sits this close to its front or back pose. At 10 deg off front
# X still reached home; at 20 deg it stalled on the gantry ~2 mm short (lb4a-3, 2026-11-02).
ROTATION_X_MOTION_TOLERANCE_DEG = 5.0
ROTATION_HOME_ORIENTATION_EPSILON_DEG = 1e-6
ROTATION_POSITION_EPSILON_DEG = 0.05
DEFAULT_STAGE_RETRACT_TARGET_MM = 3.0
DEFAULT_Z_RETRACT_TARGET_MM = 1.0
DEFAULT_ROTATION_STAGE_MAX_EXTENSION_MM = 5.0
DEFAULT_ROTATION_Z_MAX_EXTENSION_MM = 5.0
# How often a held stage looks at z's cached position (z's own wait loop refreshes it ~30 ms).
STAGE_HOLD_POLL_S = 0.005
Y_STARTUP_HOME_CLEARANCE_MM = 10.0
# What Tool.home() with no axes homes.
TOOL_AXES = (MotorName.X_AXIS, MotorName.Y_AXIS, MotorName.Z_AXIS, MotorName.STAGE, MotorName.ROTATE)
Y_STARTUP_HOME_PEAK_CURRENT = 30


@dataclass(frozen=True)
class _ExtendedYMotionScope:
    reason: str
    y_bounds: Optional[tuple[float, float]] = None


# Set only by the moves that run Y with the tool deliberately extended (IO box transfer, laser
# scan mode, bounded calibration jogs, developer-confirmed overrides). Tasks created inside the
# scope inherit it, so it must cover the whole move including its wait.
_extended_y_motion_scope: contextvars.ContextVar[Optional[_ExtendedYMotionScope]] = (
    contextvars.ContextVar("extended_y_motion_scope", default=None)
)


async def _finish_despite_cancel(
    work: Awaitable[Any],
) -> tuple[Any, asyncio.CancelledError | None]:
    """Run cleanup to completion even if this task is cancelled meanwhile.

    Returns the cleanup result and the last cancellation seen, for the caller to re-raise.
    """
    task = asyncio.ensure_future(work)
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            cancellation = cancelled
    return task.result(), cancellation


async def _stop_and_clear(motor: Motor) -> None:
    stop_method = getattr(motor, "stop", None)
    if stop_method is not None:
        await stop_method()
    clear_motion = getattr(motor, "_clear_pending_motion", None)
    if clear_motion is not None:
        clear_motion()
    else:
        setattr(motor, "_pending_motion", None)
        setattr(motor, "_target_pos", None)


async def _stop_gantry_motors(
    motors: dict[str, Motor], statuses: dict[str, MotorStatus]
) -> list[str]:
    """Stop and clear every motor together; an axis without a status yet gets STOPPED or ERROR."""
    cleanup_tasks = []
    for motor in motors.values():
        cleanup_method = getattr(motor, "_stop_and_clear_motion", None)
        cleanup_tasks.append(
            _stop_and_clear(motor) if cleanup_method is None else cleanup_method()
        )

    results = await asyncio.gather(*cleanup_tasks, return_exceptions=True)
    stop_errors = []

    for axis, result in zip(motors, results):
        if isinstance(result, Exception):
            statuses.setdefault(axis, MotorStatus.ERROR)
            stop_errors.append(f"{axis}={str(result)}")
            continue

        statuses.setdefault(axis, MotorStatus.STOPPED)

    return stop_errors


def _watch_gantry_axes(
    motors: dict[str, Motor],
    starts: dict[str, Awaitable[bool]] | None,
    timeout: float,
    should_abort: Callable[[], bool] | None,
) -> dict[asyncio.Task[MotorStatus], tuple[str, Motor]]:
    """Start one wait task per axis, each after its own start returns when `starts` is given."""

    async def start_then_wait(start: Awaitable[bool], motor: Motor) -> MotorStatus:
        if await start is False:
            return MotorStatus.STOPPED
        return await motor.wait_for_move(timeout=timeout, should_abort=should_abort)

    return {
        asyncio.create_task(
            start_then_wait(starts[axis], motor)
            if starts is not None
            else motor.wait_for_move(timeout=timeout, should_abort=should_abort)
        ): (axis, motor)
        for axis, motor in motors.items()
    }


async def _wait_for_axes(
    tasks: Collection[asyncio.Task[MotorStatus]], interlocks: list[Any], timeout: float
) -> tuple[set[asyncio.Future[Any]], set[asyncio.Future[Any]]]:
    held = [s for s in interlocks if s.blocked]
    if not held:
        return await asyncio.wait(
            set(tasks),
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
    # No deadline while held: wake when an axis finishes or the hold clears.
    # Plain Tasks, not a gather: cancelling a gather leaves an unretrieved
    # CancelledError that asyncio logs as an ERROR at GC.
    waiters = {asyncio.ensure_future(s.wait_clear()) for s in held}
    try:
        done, pending = await asyncio.wait(
            {*tasks, *waiters}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for waiter in waiters:
            waiter.cancel()
    return done - waiters, pending - waiters


def _held_seconds(interlocks: list[Any]) -> float:
    return sum(s.held_seconds() for s in interlocks)


def _status_names(statuses: dict[str, MotorStatus]) -> dict[str, str]:
    return {name: item.name for name, item in statuses.items()}


def _gantry_status_failure(statuses: dict[str, MotorStatus]) -> str | None:
    if any(status in TERMINAL_MOTOR_STATUSES for status in statuses.values()):
        return "Gantry motor error during wait"
    if any(status != MotorStatus.STOPPED for status in statuses.values()):
        return "Gantry movement ended unexpectedly"
    return None


def _record_gantry_stop_errors(error: BaseException, stop_errors: list[str]) -> None:
    if not stop_errors:
        return
    fault_context = getattr(error, "fault_context", {})
    if not isinstance(fault_context, dict):
        fault_context = {}
    fault_context["gantry_stop_errors"] = stop_errors
    setattr(error, "fault_context", fault_context)


async def gather_settled(*steps: Awaitable[Any]) -> list[Any]:
    """Run steps at once and return once every one has finished; re-raise the first failure (in step order).

    Plain gather re-raises on the first failure and leaves siblings running, so a configure
    sibling could keep writing drive registers after the caller moved on to homing.
    """
    # On outer cancellation gather(return_exceptions=True) cancels every child and waits for them.
    results = await asyncio.gather(*steps, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


async def run_together(*steps: Awaitable[Any]) -> None:
    """Run independent motions at once; the first failure stops the rest before it propagates."""
    tasks = [asyncio.ensure_future(step) for step in steps]
    try:
        await asyncio.gather(*tasks)
    except BaseException as error:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A sibling that failed while being stopped (e.g. its stop write) would otherwise
        # vanish behind the first error.
        for task in tasks:
            # gather(return_exceptions=True) swaps a cancelled task's exception for a fresh
            # CancelledError, dropping what the task attached; result() re-raises the original.
            try:
                result = task.exception() if not task.cancelled() else task.result()
            except asyncio.CancelledError as cancelled:
                result = cancelled
            if result is error:
                continue
            if isinstance(result, Exception):
                failure = repr(result)
            elif isinstance(result, asyncio.CancelledError):
                # A cancelled gantry move carries its stop failure as fault_context or a cause;
                # a plain cancellation carries neither.
                stop_errors = getattr(result, "fault_context", None)
                cause = result.__cause__
                if not stop_errors and not isinstance(cause, Exception):
                    continue
                failure = (
                    f"cancelled with {cause!r}"
                    if isinstance(cause, Exception)
                    else "cancelled"
                )
                if stop_errors:
                    failure += f" {stop_errors!r}"
            else:
                continue
            logging.getLogger(__name__).warning(
                "Concurrent motion also failed while being stopped", exc_info=result
            )
            if hasattr(error, "add_note"):
                error.add_note(f"concurrent motion also failed: {failure}")
        raise


def _is_settled_at(motor: Motor, target_mm: float) -> bool:
    """A homed axis already within the drive's settle error of its target needs no move.

    The drives stop a few hundredths short of a commanded target, so re-commanding the
    same coordinate would otherwise run a full move (and, on Y, a brake release and park).
    """
    position = getattr(motor, "_cur_pos", None)
    if getattr(motor, "_is_homed", False) is not True or not isinstance(
        position, (int, float)
    ):
        return False
    return abs(position - target_mm) <= SETTLED_ON_TARGET_TOLERANCE_MM


class RotationHomeOrientation(Enum):
    FRONT_MODULE = "front_module"
    BACK_MODULE = "back_module"


def require_grip(
    state: GripState,
    phase: str,
    *,
    is_enabled: bool = True,
    failure_code: str = GRIP_DROPPED_CODE,
) -> None:
    """Raise unless the gripper reports object contact within the grip window. A drop flag
    there is a re-seated grip (see GripState.gripped): it passes with a warning.

    A machine with gripper.object_detection_enabled false passes is_enabled=False and
    skips the check. failure_code says where the tray was last held, so a pick that never
    lifted can be cancelled without changing inventory.
    """
    if is_enabled is False:
        return
    # Every reading, not only failures: tuning open_position needs the passing margins too.
    logging.getLogger(__name__).info(
        "grip_check",
        extra={"phase": phase, "gripped": state.gripped, "grip_state": str(state)},
    )
    if not state.gripped:
        raise GripVerificationError(
            f"No grip on {phase}: {state}", failure_code=failure_code
        )
    if state.reseated:
        logging.getLogger(__name__).warning(
            "grip re-seated on %s: %s",
            phase,
            state,
            extra={"phase": phase, "grip_state": str(state)},
        )


def require_release(state: GripState, phase: str, *, is_enabled: bool = True) -> None:
    """Raise if the gripper still reports contact after a release.

    Withdrawing then would drag the tray out of its cell or the IO box, so the caller stops with
    the tool where it is. Any contact counts, not only a full grip.
    """
    if is_enabled is False:
        return
    logging.getLogger(__name__).info(
        "release_check",
        extra={"phase": phase, "holding": state.holding, "grip_state": str(state)},
    )
    if state.holding:
        raise GripVerificationError(
            f"Still holding after {phase}: {state}",
            failure_code=GRIP_RELEASE_FAILED_CODE,
        )


def rewrap_gripper_fault(error: Exception, message: str) -> Exception:
    """Re-raise a gripper fault with context, keeping grip feedback apart from servo faults."""
    if isinstance(error, GripVerificationError):
        return GripVerificationError(
            f"{message}: {error}", failure_code=error.failure_code
        )
    return GripperError(f"{message}: {error}")


def _create_motor_if_enabled(
    controller: Controller,
    motors: c.Motors,
    name: MotorName,
    safety,
    logger: logging.Logger,
    gpio=None,
    home_limit_pin: Optional[str] = None,
) -> Optional[Motor]:
    try:
        cfg: MotorConfig = motors.by_name(name)
    except KeyError:
        logger.info("Motor '%s' not found in config; skipping", name)
        return None

    if cfg.enabled is False:
        logger.info("Motor '%s' disabled via config; skipping", name)
        return None

    home_limit_input = None
    if home_limit_pin is not None and cfg.limit_switches_enabled is False:
        logger.info(
            "Motor '%s' limit switches disabled via config; skipping home limit switch '%s'",
            name,
            home_limit_pin,
        )
    elif (
        gpio is not None and home_limit_pin is not None and gpio.has_pin(home_limit_pin)
    ):
        home_limit_input = gpio.input(home_limit_pin)

    return Motor(controller, cfg, safety, home_limit_input=home_limit_input)


def derive_rotation_home_orientation(
    rotation_front: float,
    rotation_back: float,
    *,
    epsilon_deg: float = ROTATION_HOME_ORIENTATION_EPSILON_DEG,
) -> RotationHomeOrientation:
    front_distance = abs(float(rotation_front))
    back_distance = abs(float(rotation_back))

    if abs(front_distance - back_distance) <= epsilon_deg:
        raise ConfigError(
            "Cannot derive rotation home orientation: "
            "ROTATION_FRONT and ROTATION_BACK are equally close to home"
        )

    if front_distance < back_distance:
        return RotationHomeOrientation.FRONT_MODULE

    return RotationHomeOrientation.BACK_MODULE


class Tool:
    # Set in __init__; the class defaults keep a tool built without it (tests) free of invariants.
    _carry_guard: Optional[CarryGuard] = None
    _trip_latch: Optional[TripLatch] = None
    _in_io_box = False
    motion_invariants: Any = None
    # Post-place camera check, set by the API (see set_tray_clear_check).
    _tray_clear_check: Optional[
        Callable[[float, Optional[str], str], Awaitable[Any]]
    ] = None
    # Durable "a tray may be on the tool" flag, set by the API (see set_tray_latch).
    _tray_latch: Callable[[bool], None] | None = None
    tray_latched = False
    _safety: Any = None
    # The robot's operation context for the grip records, set by the robot (see
    # set_operation_context_provider).
    _operation_context_provider: Callable[[], dict[str, Any]] | None = None

    # Set from gripper.object_detection_enabled in __init__.
    is_grip_detection_enabled: bool = True

    # ------------------------------------------------------------------ #
    #  Lifecycle
    # ------------------------------------------------------------------ #

    def __init__(
        self,
        motorcontroller: Controller,
        lasercontroller: Controller,
        params: c.Tool,
        safety=None,
        gpio=None,
    ):
        self._motorcontroller = motorcontroller
        self._lasercontroller = lasercontroller
        self._params: c.Tool = params
        self._safety = safety
        self._logger = logging.getLogger(__name__)
        self._init_reporter: Optional[
            Callable[[str, str, str, Optional[str]], None]
        ] = None

        motors = self._params.motors

        self._mx: Optional[Motor] = _create_motor_if_enabled(
            motorcontroller,
            motors,
            MotorName.X_AXIS,
            safety,
            self._logger,
            gpio,
            home_limit_pin="x_lim_min",
        )

        self._my: Optional[Motor] = _create_motor_if_enabled(
            motorcontroller,
            motors,
            MotorName.Y_AXIS,
            safety,
            self._logger,
            gpio,
            home_limit_pin="y_lim_min",
        )

        self._mg: Optional[Motor] = _create_motor_if_enabled(
            motorcontroller,
            motors,
            MotorName.Z_AXIS,
            safety,
            self._logger,
            gpio,
            home_limit_pin="z_lim_min",
        )

        self._ms: Optional[Motor] = _create_motor_if_enabled(
            motorcontroller,
            motors,
            MotorName.STAGE,
            safety,
            self._logger,
            gpio,
            home_limit_pin="s_lim_min",
        )

        self._mr: Optional[Motor] = _create_motor_if_enabled(
            motorcontroller,
            motors,
            MotorName.ROTATE,
            safety,
            self._logger,
            gpio,
            home_limit_pin="r_lim_min",
        )

        if self._mx is not None and self._mr is not None:
            self._mx.set_motion_guard(self._assert_rotation_allows_x_motion)

        if self._my is not None and (self._mg is not None or self._ms is not None):
            self._my.set_motion_guard(self.assert_y_axis_clearance)

        self._gpio = gpio

        self._gs = Servo(self._motorcontroller, self._params.gripper.model_dump())
        self.is_grip_detection_enabled = self._params.gripper.object_detection_enabled
        if self.is_grip_detection_enabled is False:
            self._logger.info(
                "Gripper object detection disabled via config; picks and tray returns skip the grip check"
            )

        # One trip latch for every tool axis; see openshelf_os.motion_invariants.
        self._trip_latch = TripLatch()
        self._in_io_box = False
        self._phase_provider: Callable[[], Optional[str]] = lambda: None
        self._carry_guard = CarryGuard(
            self._gs,
            self._trip_latch,
            mode=self.carry_guard_status
            if self.carry_guard_status != "unavailable"
            else "off",
            phase=lambda: self._phase_provider(),
            in_io_box=lambda: self._in_io_box,
            moving_axes=self._moving_axes,
            logger=self._logger,
        )
        if self.carry_guard_status == "unavailable":
            self._logger.warning(
                "Carry guard unavailable: gripper object detection is off, so a tray lost in motion goes unseen"
            )
        self._gs.on_command = self._on_gripper_command
        self.motion_invariants = self._params.motion_invariants
        invariants = self.motion_invariants
        for axis, motor in self._tool_axis_motors():
            motor.set_abort_check(self._trip_latch.check)
            motor.configure_invariants(
                functools.partial(self._report_axis_invariant, axis, motor),
                position_jump_mm=None
                if invariants.position_continuity == "off"
                else invariants.position_jump_mm,
                position_check_enforced=invariants.position_continuity == "enforce",
                bus_watch_mode=invariants.bus_liveness,
                bus_read_timeout_s=invariants.bus_read_timeout_s,
                bus_max_missed_reads=invariants.bus_max_missed_reads,
            )

        self._laser_enabled = self._params.laser.enabled
        self._laser_ready = False
        self._laser = None
        self._failed_config_motors: List[Motor] = []

        if self._laser_enabled is True:
            laser_cfg = self._params.laser
            self._laser = LaserSensor(
                modbus_controller=self._lasercontroller,
                device_id=laser_cfg.device_id,
                read_function_code=laser_cfg.read_function_code,
                register_address=laser_cfg.register_address,
                register_count=laser_cfg.register_count,
                distance_register_index=laser_cfg.distance_register_index,
                distance_scale_mm=laser_cfg.distance_scale_mm,
            )

    @property
    def carry_guard_status(self) -> str:
        """off, shadow or enforce as configured; unavailable when the gripper cannot see a tray."""
        gripper = self._params.gripper
        if gripper.enabled is False or gripper.object_detection_enabled is False:
            return "unavailable"
        return gripper.carry_guard

    def _tool_axis_motors(self) -> list[tuple[str, Motor]]:
        motors = (
            (MotorName.X_AXIS, self._mx),
            (MotorName.Y_AXIS, self._my),
            (MotorName.Z_AXIS, self._mg),
            (MotorName.STAGE, self._ms),
            (MotorName.ROTATE, self._mr),
        )
        return [(axis, motor) for axis, motor in motors if motor is not None]

    def _moving_axes(self) -> tuple[str, ...]:
        return tuple(
            axis
            for axis, motor in self._tool_axis_motors()
            if motor._status == MotorStatus.MOVING
        )

    def _report_axis_invariant(
        self, axis: str, motor: Motor, kind: str, details: dict[str, Any]
    ) -> None:
        """An axis saw its own invariant broken: it moved while idle, or its bus went silent."""
        if kind == AXIS_MOVED_UNEXPECTEDLY_CODE:
            mode = self.motion_invariants.position_continuity
            axes: tuple[str, ...] = (axis,)
        else:
            mode = self.motion_invariants.bus_liveness
            # Nothing confirms the axes moving now stopped where their counters say.
            axes = tuple(sorted(set(self._moving_axes()) | {axis}))
        if mode == "enforce" and kind == AXIS_MOVED_UNEXPECTEDLY_CODE:
            motor.invalidate_position()
        report_invariant(
            self._trip_latch,
            mode=mode,
            code=kind,
            message=f"{axis} (motor {details.get('motor_id')}) {kind.replace('_', ' ')}",
            axes=axes,
            details={"axis": axis, "phase": self._phase_provider(), **details},
            logger=self._logger,
        )

    def set_tray_latch(
        self, write: Callable[[bool], None], latched: bool = False
    ) -> None:
        """`write(True)` runs before the fingers close on a tray (or the tool is found or assumed to
        hold one); `write(False)` once the tool is proven empty: withdrawn empty, or re-taught.
        `latched` is the value that survived the restart."""

        def record(value: bool) -> None:
            self.tray_latched = value
            write(value)

        self._tray_latch = record
        self.tray_latched = latched
        self._gs.on_hold = lambda: record(True)

    def _clear_tray_latch(self) -> None:
        if self._tray_latch is not None:
            self._tray_latch(False)

    def set_tray_clear_check(
        self, check: Callable[[float, Optional[str], str], Awaitable[Any]]
    ) -> None:
        """`check(retracted_at, phase, cell)` judges the tool camera after a shelf place at `cell`
        (the place coordinate as text); it returns None when off, else an outcome with `verdict`
        and `enforce`."""
        self._tray_clear_check = check

    async def _verify_tray_clear(
        self,
        retracted_at: float,
        coordinate: c.AxisCoordinate,
        event: GripEvent | None = None,
    ) -> None:
        """Stop with the tool retracted when the camera still sees the tray on the platform: the next
        gantry move would drag it out of its cell. A check that fails or times out never stops.
        `event` is written with the outcome before any stop."""
        check = self._tray_clear_check
        if check is None:
            if event is not None:
                event.emit()
            return
        phase = self._phase_provider()
        try:
            cell = f"{coordinate.s}:{coordinate.x:.0f}:{coordinate.y:.0f}"
            outcome = await asyncio.wait_for(
                check(retracted_at, phase, cell), timeout=TRAY_CLEAR_CHECK_TIMEOUT_S
            )
        except Exception as e:
            self._logger.warning("tray_clear_check unavailable: %s", e, exc_info=e)
            if event is not None:
                event.emit(tc_err=type(e).__name__)
            return
        error = None
        if (
            outcome is not None
            and outcome.verdict == "blocked"
            and outcome.enforce is True
        ):
            error = GripVerificationError(
                f"Tray still on the tool after placing at {phase}",
                failure_code=TRAY_LEFT_ON_TOOL_CODE,
            )
        if event is not None:
            event.emit(exc=error, tc=tray_clear_fields(outcome))
        if error is not None:
            raise error

    def set_phase_provider(self, provider: Callable[[], Optional[str]]) -> None:
        """The robot's current operation phase, for the invariant logs."""
        self._phase_provider = provider

    def set_operation_context_provider(
        self, provider: Callable[[], dict[str, Any]]
    ) -> None:
        """A copy of the robot's operation context (command, phase, target cell and coordinate),
        read without side effects for the grip records."""
        self._operation_context_provider = provider

    def _on_gripper_command(self) -> None:
        # Any finger command ends the carry it was watching and answers an earlier trip.
        self.clear_motion_trip()

    def clear_motion_trip(self) -> None:
        """A home or recover is the reset a trip waits for."""
        if self._carry_guard is not None:
            self._carry_guard.disarm()
        if self._trip_latch is not None:
            self._trip_latch.clear()

    @contextlib.contextmanager
    def carrying_in_io_box(self):
        """Marks the tool inside the IO box: a grip lost here is reported as left in the IO box."""
        self._in_io_box = True
        try:
            yield
        finally:
            self._in_io_box = False

    async def grip_tray(
        self,
        phase: str,
        *,
        failure_code: str = GRIP_DROPPED_CODE,
        event: GripEvent | None = None,
    ) -> GripState:
        """Close on the tray and confirm it; the carry guard then watches it until the next finger
        command. `event` (default: one labelled `phase`) records the grip, pass or fail."""
        event = GripEvent(self, phase) if event is None else event
        event.phase = phase
        await event.hold_before()
        state = None
        try:
            state = await self._gs.open()
            await event.hold_after()
            require_grip(
                state,
                phase,
                is_enabled=self.is_grip_detection_enabled,
                failure_code=failure_code,
            )
        except Exception as exc:
            event.emit(state, exc)
            raise
        event.emit(state)
        if self._carry_guard is not None:
            self._carry_guard.arm(phase)
        return state

    def _emit_init(
        self,
        component: str,
        phase: str,
        detail: str = "",
        reason: Optional[str] = None,
        code: Optional[str] = None,
        params: Optional[dict[str, object]] = None,
    ) -> None:
        reporter = getattr(self, "_init_reporter", None)
        if reporter is None:
            return
        try:
            reporter(component, phase, detail, reason, code, params)
        except Exception:
            pass

    async def _configure_axis_isolated(
        self, motor: Optional[Motor], isolate: bool
    ) -> bool:
        if motor is None:
            return True
        if isolate is False:
            await motor.configure()
            return True
        try:
            await motor.configure()
            return True
        except Exception as e:
            self._logger.warning("init motor configure failed: %s", e, exc_info=e)
            return False

    def _mark_configured_motors_ready(
        self, failed_config_motors: List[Motor], failed_components: Collection[str] = ()
    ) -> None:
        for component, motor in (
            (MotorName.X_AXIS, self._mx),
            (MotorName.Y_AXIS, self._my),
            (MotorName.Z_AXIS, self._mg),
            (MotorName.STAGE, self._ms),
            (MotorName.ROTATE, self._mr),
        ):
            if (
                motor is None
                or component in failed_components
                or self._did_motor_configure_fail(motor, failed_config_motors) is True
            ):
                continue
            self._emit_init(component, "ready")

    async def _configure_gripper_isolated(
        self, isolate: bool, reason: str, reactivate: bool
    ) -> None:
        try:
            await self._gs.configure(reason, reactivate=reactivate)
        except Exception as e:
            if isolate is False:
                raise
            self._logger.warning("init gripper configure failed: %s", e, exc_info=e)
        else:
            if reactivate is True:
                self._clear_tray_latch()
        if reactivate is False:
            self._gs.reteach_owed = True

    async def startup_gripper(self, isolate: bool, tray_may_be_on_tool: bool) -> None:
        """The finger motion configure() leaves out at startup, for a caller that watches the safety
        inputs; not for a tool that holds a tray. A tool that may stand in a cell after a cut short
        motion gets only its presets, and the re-teach waits for the home."""
        if self._params.gripper.enabled is True:
            await self._configure_gripper_isolated(
                isolate, "startup", tray_may_be_on_tool is False
            )

    def hold_gripper_activation(self, hazard: str) -> None:
        """Owe the startup activation to the next full home because of a safety input. Unlike
        defer_gripper_activation the tool is known empty, so nothing asks for a tray release."""
        if self._params.gripper.enabled is True:
            self._gs.hold_activation()
            self._logger.warning("gripper activation held until a full home: %s", hazard)

    async def wait_until_safe(self) -> None:
        """Hold a finger motion on the interlock, as every motor move holds itself: a command is
        admitted with a door open, and the gripper drive knows nothing of the safety inputs."""
        if self._safety is not None:
            await self._safety.wait_clear()

    async def reactivate_gripper(self, reason: str) -> None:
        """Re-teach the finger travel; only with the tool known empty and out in free air."""
        if self._params.gripper.enabled is True:
            await self._gs.configure(reason)
            self._clear_tray_latch()

    async def retract_held_fingers(self) -> None:
        """Before a home with the activation held for safety: nothing touched the fingers at startup,
        so retract splayed ones before the tool withdraws. The full re-teach still follows the home."""
        if self.gripper_activation_held is False or self._gs.holding is True:
            return
        # One bounded read per try, never the retry loop: a silent gripper would hold the shared
        # port for tens of seconds before every home. Three tries keep one dropped frame from
        # skipping the retract of a healthy gripper.
        for _ in range(3):
            try:
                state = await self._gs.read_state_bounded(CARRY_READ_TIMEOUT_S)
                break
            except Exception:
                continue
        else:
            # The re-teach after the home raises the real fault.
            return
        if state.activated is False:
            # Its stroke belongs after the home, in free air.
            return
        if self.is_grip_detection_enabled is True and state.holding is True:
            return
        await self.wait_until_safe()
        await self._gs.configure("home", reactivate=False)

    async def reteach_gripper_if_owed(self, reason: str) -> None:
        """After a home: re-teach a travel learned with the tool's contents unknown, unless the tool
        may hold a tray."""
        if self._params.gripper.enabled is False:
            return
        if self._gs.reteach_owed is False:
            # A held hold would never write the latch again on the next grip, so it must be off too.
            if self._gs.holding is not True and await self._reads_empty() is True:
                self._clear_tray_latch()
            return
        if await self.may_hold_tray() is True:
            self._logger.warning(
                "gripper re-teach still owed after %s: the tool may hold a tray", reason
            )
            return
        await self.wait_until_safe()
        await self._gs.configure(reason)
        self._clear_tray_latch()

    def defer_gripper_activation(self, why: str) -> None:
        """Leave the gripper unactivated and count the tool as holding a tray, so motion stays
        blocked until the operator releases it."""
        self._gs.holding = True
        self._gs.reteach_owed = True
        self._gs.activation_deferred = True
        self._logger.warning(
            "gripper activation deferred: %s and the tool may hold a tray", why
        )

    @property
    def gripper_activation_pending(self) -> bool:
        """Activation was deferred because a tray may be on the tool, and no re-teach with the tool
        empty has run since."""
        return (
            self._params.gripper.enabled is True
            and self._gs.activation_deferred is True
        )

    @property
    def gripper_activation_held(self) -> bool:
        """A safety input kept the gripper from being activated, and no full home has done it since."""
        return (
            self._params.gripper.enabled is True and self._gs.activation_held is True
        )

    async def _configure_laser_isolated(self, isolate: bool) -> None:
        if self._laser is None:
            self._logger.info("Laser disabled via config")
            return
        self._emit_init("laser", "configuring")
        try:
            await self._laser.initialize()
            self._laser_ready = True
            self._emit_init("laser", "ready")
        except Exception as e:
            self._emit_init("laser", "failed", code="laser_start_failed")
            if isolate is False:
                raise
            self._logger.warning("init laser failed", exc_info=e)

    async def configure(
        self,
        isolate: bool = False,
        home_on_init: bool = True,
        *,
        tray_may_be_on_tool: bool = False,
        reason: str = "startup",
    ) -> bool:
        """Configure the tool drives and gripper; True when it also homed the tool axes.

        tray_may_be_on_tool: durable state says a motion was cut short (a command running at the
        restart, an unfinished bin move), so a gripper that cannot read the tool empty may hold a tray.
        A startup never moves the fingers here: the safety inputs come up alongside, so the caller
        runs startup_gripper() once they are live. Otherwise the tool may stand in a cell with the
        fingers in a tray window, so the finger travel is re-taught only after the home.
        """
        try:
            configure_gripper = False
            if self._params.gripper.enabled is True:
                if await self._found_tray_on_tool() is True:
                    # Activating the gripper again may move its fingers and drop the tray
                    # somewhere in the machine, so it stays as found until the operator releases it.
                    home_on_init = False
                elif tray_may_be_on_tool is True and await self._reads_empty() is False:
                    self.defer_gripper_activation("a motion was interrupted")
                    home_on_init = False
                else:
                    configure_gripper = reason != "startup"

            if configure_gripper is True:
                await self.wait_until_safe()

            # Configure gripper, tool motors and laser concurrently: each drive's
            # 0x1122 alarm-history reset holds only its own unit_id busy while the
            # shared Modbus controller yields the bus to the other units.
            motors = (self._my, self._mx, self._mg, self._ms, self._mr)
            motor_tasks = [
                self._configure_axis_isolated(motor, isolate) for motor in motors
            ]
            extra_tasks = [self._configure_laser_isolated(isolate)]
            if configure_gripper is True:
                extra_tasks.insert(
                    0, self._configure_gripper_isolated(isolate, reason, False)
                )

            results = await gather_settled(*motor_tasks, *extra_tasks)
            motor_results = results[: len(motors)]
            failed_config_motors = [
                motor
                for motor, did_configure in zip(motors, motor_results)
                if did_configure is False and motor is not None
            ]
            self._failed_config_motors = failed_config_motors

            if home_on_init is True:
                await self.home(
                    isolate=isolate,
                    failed_config_motors=failed_config_motors,
                    y_pre_home_clearance_mm=Y_STARTUP_HOME_CLEARANCE_MM,
                )
                await self.reteach_gripper_if_owed(reason)
                return True
            self._mark_configured_motors_ready(failed_config_motors)
            return False
        except Exception as e:
            await self._handle_fault(e)

            raise MotorError(f"Tool configuration failed: {str(e)}") from e

    async def startup_home(self, isolate: bool = False) -> None:
        """Home every configured axis after configure(home_on_init=False)."""
        await self.home(
            isolate=isolate,
            failed_config_motors=self._failed_config_motors,
            y_pre_home_clearance_mm=Y_STARTUP_HOME_CLEARANCE_MM,
        )
        # An isolated home carries on past a failed axis; the stroke needs the tool out of any cell.
        if any(
            motor is not None and motor.is_homed() is not True
            for motor in (self._mg, self._ms, self._mr)
        ):
            if self._gs.reteach_owed is True:
                self._logger.warning(
                    "gripper re-teach still owed after startup: the tool did not home"
                )
            return
        try:
            await self.reteach_gripper_if_owed("startup")
        except Exception as e:
            if isolate is False:
                raise
            self._logger.warning("startup gripper re-teach failed: %s", e, exc_info=e)

    def mark_configured_motors_ready(
        self, failed_components: Collection[str] = ()
    ) -> None:
        self._mark_configured_motors_ready(
            self._failed_config_motors, failed_components
        )

    @property
    def is_tray_held(self) -> bool:
        """Holding state as last read or commanded, without touching the bus."""
        return self._gs.holding is True

    async def read_tray_held(self) -> bool:
        """Refresh the gripper's holding state from gOBJ and return it.

        The gripper is the source of truth. Without a usable reading (object detection
        disabled, a failed read, or a gripper not activated since it lost power) the last grip
        command stands, and with none since startup the tool counts as empty: there is no
        evidence either way, as before tracking existed.
        """
        if self._params.gripper.enabled is False:
            return False
        if self.is_grip_detection_enabled is True:
            try:
                state = await self._gs.read_state()
            except Exception as e:
                self._logger.warning(
                    "tray_on_tool gripper read failed; using the last grip command: %s",
                    e,
                    exc_info=e,
                )
            else:
                if state.activated is True:
                    self._gs.holding = state.holding
        return self._gs.holding is True

    async def may_hold_tray(self) -> bool:
        """Whether the tool may hold a tray: the last grip command opened the fingers, a read shows
        contact, or the gripper cannot be read. Motion that would drag a held tray (a recovery home,
        a release) stops on True. With object detection off the last grip command alone decides."""
        if self._params.gripper.enabled is False:
            return False
        if self._gs.holding is True:
            return True
        if self.is_grip_detection_enabled is False:
            return False
        # Held back for safety, the tool was known empty and nothing has gripped since: an
        # unactivated or unreadable gripper is then no sign of a tray.
        no_evidence_means_tray = self._gs.activation_held is False
        try:
            state = await self._gs.read_state()
        except Exception as e:
            self._logger.warning(
                "Gripper read failed%s",
                "; the tool may hold a tray" if no_evidence_means_tray is True else "",
                exc_info=e,
            )
            return no_evidence_means_tray
        if state.activated is False:
            # gOBJ means nothing until activated (e.g. after a power loss), so it proves no empty tool.
            return no_evidence_means_tray
        return state.holding

    async def _reads_empty(self) -> bool:
        """Unlike may_hold_tray, object detection off proves nothing: no grip command ran since startup."""
        if self.is_grip_detection_enabled is False:
            return False
        try:
            state = await self._gs.read_state()
        except Exception as e:
            self._logger.warning(
                "Gripper read failed; the tool may hold a tray", exc_info=e
            )
            return False
        return state.activated is True and state.holding is False

    async def _found_tray_on_tool(self) -> bool:
        is_held = await self.read_tray_held()
        if is_held is True:
            self._logger.warning(
                "tray_on_tool at startup: gripper left unconfigured and homing skipped"
            )
        return is_held

    async def stop(self) -> None:
        try:
            if self._mx is not None:
                await self._mx.stop()

            if self._mg is not None:
                await self._mg.stop()

            if self._mr is not None:
                await self._mr.stop()

            if self._ms is not None:
                await self._ms.stop()

            if self._my is not None:
                await self._my.stop()

        except Exception as e:
            await self._handle_fault(e)

            raise MotorError(f"Failed to stop tool: {str(e)}") from e

    async def clear_alarms(self) -> None:
        try:
            if self._mg is not None:
                await self._mg.clear_alarm()
            if self._ms is not None:
                await self._ms.clear_alarm()

        except Exception as e:
            await self._handle_fault(e)
            raise MotorError(f"Failed to clear alarms: {str(e)}") from e

    def set_motion_diagnostic_context(
        self,
        *,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        for motor in (self._mx, self._my, self._mg, self._ms, self._mr):
            if motor is not None:
                motor.set_diagnostic_context(
                    run_id=run_id, correlation_id=correlation_id
                )

    # ------------------------------------------------------------------ #
    #  Fault, status, and configuration
    # ------------------------------------------------------------------ #

    def _snapshot_motor(self, axis: str, motor: Optional[Motor]) -> dict[str, Any]:
        snapshot: dict[str, Any] = {"axis": axis, "configured": motor is not None}
        if motor is None:
            return snapshot

        for key, attr in (
            ("motor_id", "_motor_id"),
            ("position_mm", "_cur_pos"),
            ("target_mm", "_target_pos"),
            ("simulated_fault", "_simulated_fault"),
        ):
            try:
                snapshot[key] = getattr(motor, attr, None)
            except Exception as exc:
                snapshot[f"{key}_error"] = str(exc)

        try:
            status = getattr(motor, "_status", None)
            snapshot["status"] = getattr(status, "name", status)
        except Exception as exc:
            snapshot["status_error"] = str(exc)

        for key, reader in (
            ("homed", motor.is_homed),
            ("hard_stopped", motor.is_hard_stopped),
        ):
            try:
                snapshot[key] = reader()
            except Exception as exc:
                snapshot[f"{key}_error"] = str(exc)

        return snapshot

    @staticmethod
    def _safe_dump(value: Any) -> Any:
        if value is None:
            return None
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if hasattr(value, "__dataclass_fields__"):
            return {
                key: Tool._safe_dump(getattr(value, key))
                for key in value.__dataclass_fields__
            }
        if isinstance(value, dict):
            return {key: Tool._safe_dump(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [Tool._safe_dump(item) for item in value]
        return value

    def _motor_snapshot(self) -> dict[str, dict[str, Any]]:
        motors = {
            MotorName.X_AXIS: getattr(self, "_mx", None),
            MotorName.Y_AXIS: getattr(self, "_my", None),
            MotorName.Z_AXIS: getattr(self, "_mg", None),
            MotorName.STAGE: getattr(self, "_ms", None),
            MotorName.ROTATE: getattr(self, "_mr", None),
        }
        return {
            axis: self._snapshot_motor(axis, motor) for axis, motor in motors.items()
        }

    async def _handle_fault(
        self,
        exc: Exception,
        *,
        phase: str | None = None,
        coordinate: Any = None,
        axis_statuses: dict[str, Any] | None = None,
        target_position: Any = None,
    ) -> None:
        existing_context = getattr(exc, "fault_context", None)
        if existing_context is None:
            cause = getattr(exc, "__cause__", None)
            existing_context = getattr(cause, "fault_context", None)

        previous_context = (
            dict(existing_context) if isinstance(existing_context, dict) else None
        )

        context: dict[str, Any] = (
            previous_context.copy() if previous_context is not None else {}
        )
        context.update(
            {
                "exception_type": type(exc).__name__,
                "exception_message": str(exc),
                "motors": self._motor_snapshot(),
            }
        )

        if phase is not None:
            if previous_context is not None and previous_context.get("phase") != phase:
                context["previous_fault_context"] = previous_context
            context["phase"] = phase
        if coordinate is not None:
            context["coordinate"] = self._safe_dump(coordinate)
        if axis_statuses is not None:
            context["axis_statuses"] = axis_statuses
        if target_position is not None:
            context["target_position"] = target_position

        setattr(exc, "fault_context", context)
        log_warning = getattr(self._logger, "warning", None)
        if log_warning is not None:
            log_warning(
                "Tool fault detected - manual intervention required",
                extra=context,
            )

    async def get_param(self, param: str) -> Optional[Any]:
        try:
            if not hasattr(self._params.parameters, param):
                raise KeyError(f"Parameter '{param}' not found")

            return getattr(self._params.parameters, param)
        except Exception as e:
            raise ConfigError(f"Failed to get parameter {param}: {str(e)}") from e

    def _get_float_param(self, param: str, default: float) -> float:
        """Read a validated tool parameter while supporting lightweight test doubles."""
        tool_params = getattr(getattr(self, "_params", None), "parameters", None)
        return float(getattr(tool_params, param, default))

    def reload_parameters(self) -> None:
        config = load_config_file(c.CONFIG_PATH)
        tool_config = config.get("robot.tool", None)

        if tool_config is None:
            raise ConfigError("robot.tool not found in config")

        self._params = tool_config
        self._logger.info("Tool parameters reloaded from config.json")

    # ------------------------------------------------------------------ #
    #  High-level operations
    # ------------------------------------------------------------------ #

    async def pick(
        self,
        coordinate: c.AxisCoordinate,
        *,
        loaded: bool = True,
        before_approach: Callable[[], Awaitable[None]] | None = None,
        after_retract: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Pick the tray at `coordinate`; `loaded=False` only when its cell is known empty."""
        try:
            target_position = (
                RotatePosition.FRONT if coordinate.s == 0 else RotatePosition.BACK
            )

            await self._gs.safe_open()
            safe_open_trace = getattr(self._gs, "last_trace", None)
            await self._rotate_before_move(coordinate, target_position)
            await self.move(coordinate)
            # Open any door gating the cell before rotating: rotation may extend
            # the stage to its rotation-safe extension.
            if before_approach is not None:
                await before_approach()
            await self.rotate_to_position(target_position)
            await self.extend_empty(coordinate)
            grip_event = GripEvent(
                self,
                "pick grip",
                op="pick",
                coordinate=coordinate,
                loaded=loaded,
                hold=True,
                baseline=True,
            )
            grip_event.extra.update(safe_open_fields(safe_open_trace))
            await self.grip_tray(
                "grip", failure_code=GRIP_PICK_FAILED_CODE, event=grip_event
            )
            retract_event = GripEvent(
                self,
                "pick retract",
                op="pick",
                coordinate=coordinate,
                loaded=loaded,
            )
            retract_event.phase = "retract"
            retract_event.extra["ret0"] = round(time.monotonic(), 4)
            async with retract_event.sampling_gripper():
                await self.retract(loaded=loaded)
            retract_event.extra["ret1"] = round(time.monotonic(), 4)
            retract_event.check(
                await self._gs.read_state(),
                lambda state: require_grip(
                    state, "retract", is_enabled=self.is_grip_detection_enabled
                ),
            )
            if after_retract is not None:
                await after_retract()

        except Exception as e:
            if isinstance(e, FridgeSafetyError):
                raise
            await self._handle_fault(e)
            if isinstance(e, MovementError):
                raise
            raise rewrap_gripper_fault(e, "Pick operation failed") from e

    async def release(self, phase: str, *, event: GripEvent | None = None) -> None:
        """Open the fingers and confirm they hold nothing before the tool withdraws. `event`
        (default: one labelled `phase`) records the release, pass or fail."""
        event = GripEvent(self, phase) if event is None else event
        event.phase = phase
        await event.hold_before()
        state = None
        try:
            state = await self._gs.close()
            await event.hold_after()
            require_release(state, phase, is_enabled=self.is_grip_detection_enabled)
        except Exception as exc:
            event.emit(state, exc)
            raise
        event.emit(state)

    async def place(
        self,
        coordinate: c.AxisCoordinate,
        *,
        loaded: bool = True,
        before_approach: Callable[[], Awaitable[None]] | None = None,
        after_retract: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Set the gripped tray down at `coordinate`; `loaded=False` only for a known-empty tray."""
        try:
            target_position = (
                RotatePosition.FRONT if coordinate.s == 0 else RotatePosition.BACK
            )

            await self._rotate_before_move(coordinate, target_position)
            await self.move(coordinate)
            # Open any door gating the cell before rotating: rotation may extend
            # the stage to its rotation-safe extension.
            if before_approach is not None:
                await before_approach()
            await self.rotate_to_position(target_position)

            def place_event(label: str, *, hold: bool = False) -> GripEvent:
                return GripEvent(
                    self,
                    label,
                    op="place",
                    coordinate=coordinate,
                    loaded=loaded,
                    hold=hold,
                )

            # A tray lost on the way would pass the release check and read as placed.
            place_event("place arrival").check(
                await self._gs.read_state(),
                lambda state: require_grip(
                    state,
                    "place arrival",
                    is_enabled=self.is_grip_detection_enabled,
                ),
            )
            await self.extend(coordinate, loaded=loaded)
            await self.release(
                "place release", event=place_event("place release", hold=True)
            )
            retracted_event = place_event("place retracted")
            stage_hold_mm = float(
                getattr(
                    getattr(self, "_params", None), "place_retract_stage_hold_mm", 0.0
                )
                or 0.0
            )
            retracted_event.extra["ret0"] = round(time.monotonic(), 4)
            async with retracted_event.sampling_gripper(coarse=False):
                await self.retract_empty(
                    stage_hold_mm=stage_hold_mm, trace=retracted_event.extra
                )
            retracted_at = time.monotonic()
            retracted_event.extra["ret1"] = round(retracted_at, 4)
            await self._verify_tray_clear(retracted_at, coordinate, retracted_event)
            if after_retract is not None:
                await after_retract()

        except Exception as e:
            if isinstance(e, FridgeSafetyError):
                raise
            await self._handle_fault(e)

            if isinstance(e, MovementError):
                raise

            raise rewrap_gripper_fault(e, "Place operation failed") from e

    # ------------------------------------------------------------------ #
    #  Laser
    # ------------------------------------------------------------------ #

    async def get_laser_distance(
        self, *, timeout_s: Optional[float] = None
    ) -> Optional[float]:
        if self._laser_enabled is False or self._laser is None:
            return None

        if self._laser_ready is False:
            raise ConfigError("Laser is not initialized")

        if timeout_s is None:
            return await self._laser.read_distance_mm()

        return await self._laser.read_distance_mm(timeout_s=timeout_s)

    # ------------------------------------------------------------------ #
    #  Gantry movement
    # ------------------------------------------------------------------ #

    async def move(self, coordinate: c.AxisCoordinate) -> None:
        if self._mx is None or self._my is None:
            raise MotorError("Gantry motors (x_axis, y_axis) required for movement")

        async def stop_gantry_axes() -> list[str]:
            async def stop_motor(motor: Motor) -> None:
                cleanup_method = getattr(motor, "_stop_and_clear_motion", None)
                if cleanup_method is not None:
                    await cleanup_method()
                    return

                stop_method = getattr(motor, "stop", None)
                if stop_method is not None:
                    await stop_method()

            stop_results = await asyncio.gather(
                stop_motor(self._mx),
                stop_motor(self._my),
                return_exceptions=True,
            )
            return [
                f"{axis}={result}"
                for axis, result in zip((MotorName.X_AXIS, MotorName.Y_AXIS), stop_results)
                if isinstance(result, Exception)
            ]

        def attach_stop_errors(error: BaseException, stop_errors: list[str]) -> None:
            if not stop_errors:
                return

            fault_context = getattr(error, "fault_context", {})
            if not isinstance(fault_context, dict):
                fault_context = {}
            fault_context["gantry_stop_errors"] = stop_errors
            setattr(error, "fault_context", fault_context)

        try:
            await self._ensure_retracted()
            moving = [
                (axis, motor, target)
                for axis, motor, target in (
                    (MotorName.Y_AXIS, self._my, coordinate.y),
                    (MotorName.X_AXIS, self._mx, coordinate.x),
                )
                if _is_settled_at(motor, target) is False
                and self._holds_commanded_target(axis, motor, target) is False
            ]
            # A hold already active is waited out here: the starts below run inside the gantry
            # deadline, which must not be spent on a hold that was there before the move began.
            held = {
                id(s): s
                for _, m, _ in moving
                if (s := getattr(m, "_safety", None)) is not None
            }
            for safety in held.values():
                await safety.wait_clear()
            # Started together, X is already moving while Y waits out its brake release, and
            # each axis is watched from its own start rather than once both have started.
            await self.gantry_wait(
                starts={
                    axis: motor.move_to_position_no_wait(target)
                    for axis, motor, target in moving
                }
            )

        except asyncio.CancelledError as e:
            stop_errors, cancellation = await _finish_despite_cancel(stop_gantry_axes())
            attach_stop_errors(e, stop_errors)
            if cancellation is not None:
                attach_stop_errors(cancellation, stop_errors)
                raise cancellation
            raise
        except Exception as e:
            stop_errors, cancellation = await _finish_despite_cancel(stop_gantry_axes())
            attach_stop_errors(e, stop_errors)
            if cancellation is not None:
                if hasattr(cancellation, "add_note"):
                    cancellation.add_note(
                        f"Gantry movement error interrupted by cancellation: {e!r}"
                    )
                if hasattr(e, "fault_context"):
                    setattr(cancellation, "fault_context", getattr(e, "fault_context"))
                raise cancellation from e
            await self._handle_fault(e, phase="gantry.move", coordinate=coordinate)
            err = MovementError(f"Gantry movement failed: {str(e)}")
            if hasattr(e, "fault_context"):
                setattr(err, "fault_context", getattr(e, "fault_context"))
            raise err from e

    def _holds_commanded_target(self, axis: str, motor: Motor, target: float) -> bool:
        """The drive already holds this target's pulses, so re-commanding it sends zero pulses
        and only waits out a no-op move (lb4a-9: 278/668 places re-commanded x ~0.1 mm short
        of the cell, ~0.7 s each, and x never moved)."""
        holds = getattr(motor, "holds_pulse_target", None)
        if holds is None or holds(target) is not True:
            return False
        self._logger.debug(
            "Gantry axis already holds its commanded pulse target; not re-commanded",
            extra={
                "axis": axis,
                "position_mm": getattr(motor, "_cur_pos", None),
                "target_mm": target,
            },
        )
        return True

    def x_axis_travel_middle_mm(self) -> float:
        """Return the midpoint of the configured X-axis travel."""
        if self._mx is None:
            raise ConfigError("X-axis motor is not configured")

        lower_lim = float(getattr(self._mx._params, "lower_lim", 0.0))
        return (lower_lim + float(self._mx._params.lim)) / 2.0

    def _commanded_gantry_motors(
        self, starts: dict[str, Awaitable[bool]] | None
    ) -> dict[str, Motor]:
        gantry_motors = {MotorName.X_AXIS: self._mx, MotorName.Y_AXIS: self._my}
        if starts is not None:
            return {axis: gantry_motors[axis] for axis in starts}
        missing_pending_marker = object()
        return {
            axis: motor
            for axis, motor in gantry_motors.items()
            if getattr(motor, "_pending_motion", missing_pending_marker) is not None
        }

    async def gantry_wait(
        self,
        timeout_seconds: float = GANTRY_OUTER_TIMEOUT,
        should_abort: Callable[[], bool] | None = None,
        starts: dict[str, Awaitable[bool]] | None = None,
    ) -> None:
        """Wait for the commanded gantry axes, stopping both if either fails.

        `starts` maps an axis to the coroutine that starts its move; each axis is then
        watched as soon as its own start returns, and a failed start stops the other.
        """
        if self._mx is None or self._my is None:
            raise MotorError("Gantry motors (x_axis, y_axis) required for gantry wait")

        start_time = time.monotonic()
        axis_statuses: dict[str, str] = {}

        try:
            remaining_timeout = max(0.1, min(GANTRY_WAIT_TIMEOUT, timeout_seconds))
            commanded_motors = self._commanded_gantry_motors(starts)

            if commanded_motors == {}:
                self._logger.info(
                    "Gantry wait skipped because no axes were commanded",
                    extra={"elapsed_s": time.monotonic() - start_time},
                )
                return

            wait_timeout = remaining_timeout
            # A guard hold pauses the motors mid-move; that time is not spent on the deadline,
            # or a door held open past it would read as a gantry fault (crash) on resume.
            interlocks = list(
                {
                    id(s): s
                    for m in commanded_motors.values()
                    if (s := getattr(m, "_safety", None)) is not None
                }.values()
            )
            held_at_start = _held_seconds(interlocks)

            tasks = _watch_gantry_axes(
                commanded_motors, starts, wait_timeout, should_abort
            )
            statuses: dict[str, MotorStatus] = {}

            async def stop_all_and_drain(
                pending_tasks: set[asyncio.Task[MotorStatus]],
            ) -> list[str]:
                nonlocal axis_statuses

                stop_errors = await _stop_gantry_motors(commanded_motors, statuses)
                for pending_task in pending_tasks:
                    pending_task.cancel()
                await asyncio.gather(*pending_tasks, return_exceptions=True)
                axis_statuses = _status_names(statuses)
                return stop_errors

            try:
                while tasks:
                    remaining_timeout = timeout_seconds - (
                        time.monotonic()
                        - start_time
                        - (_held_seconds(interlocks) - held_at_start)
                    )

                    if remaining_timeout <= 0:
                        stop_errors = await stop_all_and_drain(set(tasks))
                        if stop_errors:
                            self._logger.error(
                                "Failed to stop gantry after timeout: %s",
                                ", ".join(stop_errors),
                            )
                        raise MotorWaitTimeoutError(
                            f"Gantry wait exceeded {timeout_seconds}s timeout"
                        )

                    done, pending = await _wait_for_axes(
                        tasks, interlocks, remaining_timeout
                    )
                    if not done:
                        # Timed out, or a hold ran out the wait: the top re-checks the deadline.
                        continue

                    for task in done:
                        axis, _motor = tasks.pop(task)

                        if task.cancelled() is True:
                            await stop_all_and_drain(pending)
                            raise asyncio.CancelledError()

                        exc = task.exception()
                        if exc is not None:
                            statuses[axis] = MotorStatus.ERROR
                            # The other axis may already be moving (a start can fail after
                            # its sibling triggered), so its stop finishes even if this
                            # task is cancelled meanwhile.
                            stop_errors, cancellation = await _finish_despite_cancel(
                                stop_all_and_drain(pending)
                            )
                            _record_gantry_stop_errors(exc, stop_errors)
                            if cancellation is not None:
                                raise cancellation from exc
                            raise exc

                        statuses[axis] = task.result()

                    failure = _gantry_status_failure(statuses)
                    if failure is not None:
                        stop_errors = await stop_all_and_drain(pending)
                        axis_statuses = _status_names(statuses)
                        error = MovementError(
                            f"{failure}: "
                            f"x={axis_statuses.get(MotorName.X_AXIS, 'UNKNOWN')}, "
                            f"y={axis_statuses.get(MotorName.Y_AXIS, 'UNKNOWN')}"
                        )
                        _record_gantry_stop_errors(error, stop_errors)
                        raise error
            except asyncio.CancelledError:
                await asyncio.shield(stop_all_and_drain(set(tasks)))
                raise

            axis_statuses = _status_names(statuses)

            log_info = getattr(self._logger, "info", None)
            if log_info is not None:
                log_info(
                    "Gantry wait completed",
                    extra={
                        "axis_statuses": axis_statuses,
                        "elapsed_s": time.monotonic() - start_time,
                    },
                )

            return
        except MotorWaitTimeoutError:
            raise
        except MovementError as e:
            await self._handle_fault(
                e,
                phase="gantry.wait",
                axis_statuses=axis_statuses,
            )
            raise
        except Exception as e:
            await self._handle_fault(
                e, phase="gantry.wait", axis_statuses=axis_statuses
            )
            raise MovementError(f"Gantry wait failed: {str(e)}") from e

    def _tool_clearance_limits(self) -> list[tuple[str, Motor, float]]:
        """(axis, motor, maximum mm) for each enabled tool axis Y may travel past.

        The maximum is the bound a retract certifies (_move_axis_to_retracted_position), floored
        at the retract target, so every completed retract passes the Y guard.
        """
        limits: list[tuple[str, Motor, float]] = []
        if self._mg is not None:
            limits.append(
                (
                    MotorName.Z_AXIS,
                    self._mg,
                    max(
                        self._get_float_param(
                            "ROTATION_Z_MAX_EXTENSION_MM",
                            DEFAULT_ROTATION_Z_MAX_EXTENSION_MM,
                        ),
                        self._get_float_param(
                            "Z_RETRACT_POSITION_MM", DEFAULT_Z_RETRACT_TARGET_MM
                        )
                        + SETTLED_ON_TARGET_TOLERANCE_MM,
                    ),
                )
            )
        if self._ms is not None:
            limits.append(
                (
                    MotorName.STAGE,
                    self._ms,
                    max(
                        self._get_float_param(
                            "ROTATION_STAGE_MAX_EXTENSION_MM",
                            DEFAULT_ROTATION_STAGE_MAX_EXTENSION_MM,
                        ),
                        self._get_float_param(
                            "STAGE_RETRACT_POSITION_MM", DEFAULT_STAGE_RETRACT_TARGET_MM
                        )
                        + SETTLED_ON_TARGET_TOLERANCE_MM,
                    ),
                )
            )
        return limits

    @staticmethod
    def _is_axis_homed(motor: Motor) -> bool:
        return getattr(motor, "_is_homed", False) is True

    @staticmethod
    async def _read_trusted_position(motor: Motor) -> float:
        # strict: a persistent garbage read raises instead of returning the cached position.
        return float(await motor.get_position(strict=True))

    async def tool_clearance_problems(self) -> tuple[list[str], list[str]]:
        """(unhomed axes, extended axes as "axis=pos>max") for the tool axes Y must clear."""
        unhomed: list[str] = []
        extended: list[str] = []
        for axis, motor, maximum_mm in self._tool_clearance_limits():
            if self._is_axis_homed(motor) is False:
                unhomed.append(axis)
                continue
            position_mm = await self._read_trusted_position(motor)
            if position_mm > maximum_mm:
                extended.append(
                    f"{axis}={position_mm:.3f}mm exceeds {maximum_mm:.3f}mm"
                )
        return unhomed, extended

    def tool_axes_not_retracted(self) -> list[str]:
        """Tool axes not known retracted from the last tracked positions, without a bus read."""
        axes: list[str] = []
        for axis, motor, maximum_mm in self._tool_clearance_limits():
            position_mm = getattr(motor, "_cur_pos", None)
            if (
                self._is_axis_homed(motor) is False
                or isinstance(position_mm, (int, float)) is False
                or float(position_mm) > maximum_mm
            ):
                axes.append(axis)
        return axes

    @staticmethod
    def _validate_y_bounds(y_bounds: tuple[float, float]) -> tuple[float, float]:
        if isinstance(y_bounds, (tuple, list)) is False or len(y_bounds) != 2:
            raise ValueError(
                "Extended Y-axis motion bounds must be a (min_y, max_y) pair"
            )
        low_raw, high_raw = y_bounds
        if isinstance(low_raw, bool) or isinstance(high_raw, bool):
            raise ValueError("Extended Y-axis motion bounds must be finite numbers")
        try:
            min_y = float(low_raw)
            max_y = float(high_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Extended Y-axis motion bounds must be finite numbers"
            ) from exc
        if not math.isfinite(min_y) or not math.isfinite(max_y):
            raise ValueError("Extended Y-axis motion bounds must be finite numbers")
        if min_y > max_y:
            raise ValueError(
                f"Extended Y-axis motion bounds are inverted: {min_y:.3f}mm > {max_y:.3f}mm"
            )
        return (min_y, max_y)

    @contextlib.contextmanager
    def allow_extended_y_motion(
        self,
        reason: str,
        *,
        y_bounds: Optional[tuple[float, float]] = None,
    ):
        """Let Y move with the stage or Z extended inside this scope; the guard still runs elsewhere.

        When `y_bounds=(min_y, max_y)` is set, `assert_y_axis_clearance` accepts only finite
        absolute targets inside `[min_y, max_y]` and refuses unbounded moves such as `jog()` or
        `home()`. A nested scope can narrow an outer bounded window, never widen or drop it.
        """
        validated_bounds = (
            None if y_bounds is None else self._validate_y_bounds(y_bounds)
        )
        parent = _extended_y_motion_scope.get()
        effective_bounds = validated_bounds
        if parent is not None and parent.y_bounds is not None:
            if validated_bounds is None:
                effective_bounds = parent.y_bounds
            else:
                low = max(parent.y_bounds[0], validated_bounds[0])
                high = min(parent.y_bounds[1], validated_bounds[1])
                if low > high:
                    raise ValueError(
                        f"Nested extended Y-axis motion bounds [{validated_bounds[0]:.3f}, {validated_bounds[1]:.3f}]mm "
                        f"do not overlap active bounds [{parent.y_bounds[0]:.3f}, {parent.y_bounds[1]:.3f}]mm"
                    )
                effective_bounds = (low, high)
        token = _extended_y_motion_scope.set(
            _ExtendedYMotionScope(reason=reason, y_bounds=effective_bounds)
        )
        if effective_bounds is None:
            self._logger.info("Y-axis tool clearance guard bypassed: %s", reason)
        else:
            self._logger.info(
                "Y-axis tool clearance guard bounded to [%.3f, %.3f]mm: %s",
                effective_bounds[0],
                effective_bounds[1],
                reason,
            )
        try:
            yield
        finally:
            _extended_y_motion_scope.reset(token)

    async def io_box_y_transfer(
        self,
        target_mm: float,
        *,
        reason: str,
        y_bounds: tuple[float, float],
    ) -> None:
        """The IO box transfer: Y moves with the tool extended, inside `y_bounds`.

        A drive fault becomes MovementError as in every other tool move, so the worker crashes
        and marks Y needs-home instead of reporting a plain command failure. The message keeps
        the hardware text ("motor <id>") that needs-home is inferred from.
        """
        if self._my is None:
            raise ConfigError("Y-axis motor not configured")
        parked_before = await self._read_parked_axes()
        try:
            with self.allow_extended_y_motion(reason, y_bounds=y_bounds):
                await self._my.move_to_position(target_mm)
        except HardwareError as e:
            await self._handle_fault(
                e, phase="io_box.y_axis_transfer", target_position=target_mm
            )
            err = MovementError(f"IO box y-axis transfer failed: {e}")
            if hasattr(e, "fault_context"):
                setattr(err, "fault_context", getattr(e, "fault_context"))
            raise err from e
        await self._check_parked_axes(parked_before)

    async def _read_parked_axes(self) -> dict[str, float]:
        """X, stage and Z positions around the IO box transfer: only Y may move, and a tray
        snagged on something in the box drags the tool axes holding it."""
        if (
            self.motion_invariants is None
            or self.motion_invariants.position_continuity == "off"
        ):
            return {}
        parked = {MotorName.X_AXIS: self._mx, MotorName.STAGE: self._ms, MotorName.Z_AXIS: self._mg}
        positions: dict[str, float] = {}
        for axis, motor in parked.items():
            if motor is None or not self._is_axis_homed(motor):
                continue
            try:
                positions[axis] = await self._read_trusted_position(motor)
            except HardwareError as e:
                if self.motion_invariants.position_continuity != "enforce":
                    # shadow never stops motion: the axis is left out and so not compared
                    self._logger.warning(
                        "Parked-axis read failed for %s; not compared: %s",
                        axis,
                        e,
                        exc_info=e,
                    )
                    continue
                err = MovementError(f"IO box parked-axis read failed for {axis}: {e}")
                if hasattr(e, "fault_context"):
                    setattr(err, "fault_context", getattr(e, "fault_context"))
                raise err from e
        return positions

    async def _check_parked_axes(self, before: dict[str, float]) -> None:
        if not before:
            return
        after = await self._read_parked_axes()
        tolerance = self.motion_invariants.position_jump_mm
        moved = {
            axis: round(after[axis] - before[axis], 3)
            for axis in before
            if axis in after and abs(after[axis] - before[axis]) > tolerance
        }
        if not moved:
            return
        report_invariant(
            self._trip_latch,
            mode=self.motion_invariants.position_continuity,
            code=AXIS_MOVED_UNEXPECTEDLY_CODE,
            message=f"Parked axes moved during the IO box transfer: {moved}",
            axes=tuple(sorted(moved)),
            details={
                "phase": self._phase_provider(),
                "moved_mm": moved,
                "tolerance_mm": tolerance,
            },
            logger=self._logger,
        )
        if (
            self._trip_latch is not None
            and (trip := self._trip_latch.check()) is not None
        ):
            for axis in moved:
                dict(self._tool_axis_motors())[axis].invalidate_position()
            raise trip

    async def assert_y_axis_clearance(self, target_mm: Optional[float] = None) -> None:
        scope = _extended_y_motion_scope.get()
        if scope is not None:
            if scope.y_bounds is None:
                return
            min_y, max_y = scope.y_bounds
            if target_mm is None:
                raise YAxisClearanceError(
                    f"Unsafe y_axis motion ({scope.reason}): unbounded motion (jog/home) is not allowed "
                    f"while y_axis is restricted to [{min_y:.3f}, {max_y:.3f}]mm"
                )
            if isinstance(target_mm, bool):
                raise YAxisClearanceError(
                    f"Unsafe y_axis motion ({scope.reason}): invalid target {target_mm!r} "
                    f"outside allowed window [{min_y:.3f}, {max_y:.3f}]mm"
                )
            try:
                target = float(target_mm)
            except (TypeError, ValueError) as exc:
                raise YAxisClearanceError(
                    f"Unsafe y_axis motion ({scope.reason}): invalid target {target_mm!r} "
                    f"outside allowed window [{min_y:.3f}, {max_y:.3f}]mm"
                ) from exc
            if not math.isfinite(target) or target < min_y or target > max_y:
                raise YAxisClearanceError(
                    f"Unsafe y_axis target {target_mm!r} ({scope.reason}): "
                    f"outside allowed window [{min_y:.3f}, {max_y:.3f}]mm"
                )
            return
        unhomed, extended = await self.tool_clearance_problems()
        problems = [f"{axis} is not homed" for axis in unhomed] + extended
        if problems:
            raise YAxisClearanceError(
                "Unsafe tool clearance for y_axis motion: " + "; ".join(problems)
            )

    async def _ensure_retracted(self) -> None:
        unhomed, extended = await self.tool_clearance_problems()
        if unhomed:
            # An unhomed axis reads 0 wherever it stands; retracting to a coordinate cannot help.
            raise YAxisClearanceError(
                "Unsafe tool clearance for gantry motion: "
                + ", ".join(unhomed)
                + " not homed"
            )
        if extended:
            self._logger.info("Retracting before gantry move: %s", "; ".join(extended))
            await self.retract_empty()

    # ------------------------------------------------------------------ #
    #  Rotation
    # ------------------------------------------------------------------ #

    async def rotate_to_position(
        self, position: RotatePosition, *, next_x_mm: float | None = None
    ) -> None:
        """Turn to `position`, then put X back where it was.

        Give `next_x_mm` when a move to that X follows: X then stays where it turned, and
        rotate_loc "either" turns at the end that makes the whole trip shortest.
        """
        if self._mr is None:
            raise MotorError("Rotate motor required for rotation")

        try:
            param = "ROTATION_FRONT" if position == RotatePosition.FRONT else "ROTATION_BACK"
            target_angle = await self.get_param(param)

            if target_angle is None:
                raise ConfigError(f"Missing rotation parameter: {param}")

            if await self.is_rotation_at_position(target_angle):
                return

            original_x = await self.ensure_safe_rotation_x_position(next_x_mm=next_x_mm)

            try:
                async with self.fridge_door_open_for_turn(target_angle):
                    await self.ensure_safe_rotation_stage_extension()
                    await self._mr.move_to_position(target_angle)
            finally:
                if next_x_mm is None:
                    await self.restore_safe_rotation_x_position(original_x)

        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(f"Tool rotation failed: {str(e)}") from e

    async def _rotate_before_move(
        self, coordinate: c.AxisCoordinate, position: RotatePosition
    ) -> None:
        """Turn to `position` before a gantry move to a target X outside the rotation window, or
        before any gantry move when rotate_loc sets where to turn.

        Turning after the move sends X back into the window and out to the target again; turning
        first, at the window point nearest the current X, keeps X on its way. Not where rotation
        extends the stage: a door gating the cell must open before that extension.
        """
        x_motor = getattr(self, "_mx", None)
        rotate_motor = getattr(self, "_mr", None)
        stage_motor = getattr(self, "_ms", None)
        if x_motor is None or rotate_motor is None:
            return
        if (
            getattr(x_motor, "_is_homed", True) is False
            or getattr(rotate_motor, "_is_homed", True) is False
        ):
            return
        if stage_motor is not None and getattr(
            stage_motor._params, "rotation_safe_stage_extension_enabled", False
        ):
            return

        if self._rotate_loc() == RotateLoc.NEITHER and self._x_rotation().can_rotate_at_x(
            float(coordinate.x), RotateLoc.NEITHER
        ):
            return

        target_angle = await self.get_param(
            "ROTATION_FRONT" if position == RotatePosition.FRONT else "ROTATION_BACK"
        )
        if target_angle is None or await self.is_rotation_at_position(target_angle):
            return

        await self._ensure_retracted()
        await self.rotate_to_position(position, next_x_mm=float(coordinate.x))

    async def move_facing(
        self, coordinate: c.AxisCoordinate, position: RotatePosition
    ) -> None:
        """Move to `coordinate` turned to `position`, turning first where that saves an X detour."""
        await self._rotate_before_move(coordinate, position)
        await self.move(coordinate)
        await self.rotate_to_position(position)

    async def rotate_to_home_orientation(
        self,
        *,
        should_ensure_safe_stage_extension: bool = True,
        should_ensure_safe_x_position: bool = True,
    ) -> bool:
        """Turn to the home orientation; True when the stage was extended for the turn."""
        if self._mr is None:
            raise MotorError("Rotate motor required for rotation")

        try:
            rotation_front = await self.get_param("ROTATION_FRONT")
            rotation_back = await self.get_param("ROTATION_BACK")

            if rotation_front is None or rotation_back is None:
                raise ConfigError("Missing ROTATION_FRONT or ROTATION_BACK parameter")

            orientation = derive_rotation_home_orientation(
                float(rotation_front), float(rotation_back)
            )
            target_angle = float(rotation_front)

            if orientation == RotationHomeOrientation.BACK_MODULE:
                target_angle = float(rotation_back)

            if await self.is_rotation_at_position(target_angle):
                return False

            original_x = (
                await self.ensure_safe_rotation_x_position()
                if should_ensure_safe_x_position is True
                else None
            )
            did_extend_stage = False

            try:
                async with self.fridge_door_open_for_turn(target_angle):
                    if should_ensure_safe_stage_extension is True:
                        did_extend_stage = await self.ensure_safe_rotation_stage_extension()

                    await self._mr.move_to_position(target_angle)
            finally:
                if original_x is not None:
                    await self.restore_safe_rotation_x_position(original_x)

            return did_extend_stage

        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(
                f"Tool rotation to home orientation failed: {str(e)}"
            ) from e

    async def is_rotation_at_position(self, target_angle: float) -> bool:
        if self._mr is None:
            raise MotorError("Rotate motor required for rotation")

        current_angle = await self._mr.get_position()

        return (
            abs(float(current_angle) - float(target_angle))
            <= ROTATION_POSITION_EPSILON_DEG
        )

    # ------------------------------------------------------------------ #
    #  Fridge door around a turn
    # ------------------------------------------------------------------ #

    def set_fridge(self, fridge: "DemoFridge") -> None:
        """Turn only past an open fridge door: the back of the tool swings through its plane."""
        self._fridge = fridge
        if self._mr is not None:
            self._mr.set_motion_guard(self._assert_fridge_door_allows_turn)

    async def is_straight(self) -> bool:
        """Whether the tool is known to face the front or the back."""
        if self._mr is None or self._mr.read_home_limit() is True:
            return True
        return self._mr.is_homed() is True and await self._rotation_off_x_pose() is None

    async def _turn_clears_closed_fridge_door(self, target_angle: float | None) -> bool:
        """Whether the tool stays at its front or back pose; None is a home, which ends at 0."""
        if target_angle is None:
            if self._mr.read_home_limit() is True:
                return True
            target_angle = 0.0
        if self._mr.is_homed() is not True:
            return False
        angle = float(await self._mr.get_position())
        for param in ("ROTATION_FRONT", "ROTATION_BACK"):
            pose = await self.get_param(param)
            if pose is not None and all(
                abs(value - float(pose)) <= ROTATION_X_MOTION_TOLERANCE_DEG
                for value in (angle, float(target_angle))
            ):
                return True
        return False

    async def _assert_fridge_door_allows_turn(self, target_angle: float | None) -> None:
        """Rotate guard, on every turn and home however it was started."""
        if await self._turn_clears_closed_fridge_door(target_angle):
            return
        if self._mx is None:
            raise RotationClearanceError("X-axis motor required to rotate past the fridge door")
        x_mm = float(await self._mx.get_position())
        if self._fridge.is_open_for_turn(x_mm) is False:
            raise RotationClearanceError(
                f"Fridge door is not open for a tool turn at x_axis={x_mm:.3f}mm"
            )

    @contextlib.asynccontextmanager
    async def fridge_door_open_for_turn(
        self, target_angle: float | None, *, x_mm: float | None = None
    ) -> AsyncIterator[None]:
        """Hold the fridge door, on a machine with one, open for a turn to `target_angle` (None: a
        home) at `x_mm`, by default the current X."""
        fridge = getattr(self, "_fridge", None)
        if (
            fridge is None
            or self._mx is None
            or await self._turn_clears_closed_fridge_door(target_angle)
        ):
            yield
            return
        # A tool still out in a cell must be refused before the door moves.
        await self._assert_rotation_clearance(before_x_motion=True)
        if x_mm is None:
            x_mm = float(await self._mx.get_position())
        async with fridge.open_for_turn(x_mm):
            yield

    async def is_rotated_back(self) -> bool:
        """Return whether the rotate motor is at the configured back angle."""
        rotation_back = await self.get_param("ROTATION_BACK")
        if rotation_back is None:
            raise ConfigError("Missing ROTATION_BACK parameter")

        return await self.is_rotation_at_position(float(rotation_back))

    async def ensure_safe_rotation_stage_extension(
        self, *, allow_unhomed_x: bool = False
    ) -> bool:
        """Prepare the stage and verify both tool axes are safe for rotation.

        Some machines require a minimum stage extension while rotating. All
        others use the configured maximum stage and Z extensions as a
        retract-before-rotate interlock. `allow_unhomed_x`: see
        ensure_safe_rotation_x_position.
        """
        did_extend = False
        stage_position: float | None = None
        stage_extension_enabled = False

        if self._ms is not None:
            stage_extension_enabled = getattr(
                self._ms._params,
                "rotation_safe_stage_extension_enabled",
                False,
            )
            stage_position = float(await self._ms.get_position())

            if stage_extension_enabled is True:
                safe_extension_mm = float(
                    self._ms._params.rotation_safe_stage_extension_mm
                )
                stage_limit = float(self._ms._params.lim)

                if safe_extension_mm > stage_limit:
                    raise ConfigError(
                        "rotation_safe_stage_extension_mm exceeds stage limit "
                        f"({safe_extension_mm} > {stage_limit})"
                    )

                if stage_position < safe_extension_mm:
                    await self._ms.move_to_position(safe_extension_mm)
                    did_extend = True
                    stage_position = float(await self._ms.get_position())

        await self._assert_rotation_clearance(
            stage_position=stage_position,
            stage_extension_enabled=stage_extension_enabled,
            allow_unhomed_x=allow_unhomed_x,
        )
        return did_extend

    async def _assert_rotation_clearance(
        self,
        *,
        stage_position: float | None = None,
        stage_extension_enabled: bool | None = None,
        before_x_motion: bool = False,
        allow_unhomed_x: bool = False,
    ) -> None:
        # before_x_motion: only check that Z and the stage are retracted enough for X to move
        # sideways; the stage may sit anywhere up to its safe extension and X is not checked.
        unsafe: list[str] = []

        if self._ms is not None:
            if stage_position is None:
                stage_position = float(await self._ms.get_position())
            if stage_extension_enabled is None:
                stage_extension_enabled = getattr(
                    self._ms._params,
                    "rotation_safe_stage_extension_enabled",
                    False,
                )

            if stage_extension_enabled is True and before_x_motion:
                maximum_stage_mm = float(
                    self._ms._params.rotation_safe_stage_extension_mm
                )
                if stage_position > maximum_stage_mm:
                    unsafe.append(
                        f"stage={stage_position:.3f}mm exceeds maximum "
                        f"{maximum_stage_mm:.3f}mm"
                    )
            elif stage_extension_enabled is True:
                # The rotation-safe extension is the only extended stage a turn allows.
                minimum_stage_mm = float(
                    self._ms._params.rotation_safe_stage_extension_mm
                )
                maximum_stage_mm = max(
                    minimum_stage_mm + SETTLED_ON_TARGET_TOLERANCE_MM,
                    self._get_float_param(
                        "ROTATION_STAGE_MAX_EXTENSION_MM",
                        DEFAULT_ROTATION_STAGE_MAX_EXTENSION_MM,
                    ),
                )
                if stage_position < minimum_stage_mm:
                    unsafe.append(
                        f"stage={stage_position:.3f}mm is below required "
                        f"{minimum_stage_mm:.3f}mm"
                    )
                elif stage_position > maximum_stage_mm:
                    unsafe.append(
                        f"stage={stage_position:.3f}mm exceeds maximum "
                        f"{maximum_stage_mm:.3f}mm"
                    )
            else:
                maximum_stage_mm = self._get_float_param(
                    "ROTATION_STAGE_MAX_EXTENSION_MM",
                    DEFAULT_ROTATION_STAGE_MAX_EXTENSION_MM,
                )
                if stage_position > maximum_stage_mm:
                    unsafe.append(
                        f"stage={stage_position:.3f}mm exceeds maximum "
                        f"{maximum_stage_mm:.3f}mm"
                    )

        z_motor = getattr(self, "_mg", None)
        if z_motor is not None:
            z_position = float(await z_motor.get_position())
            maximum_z_mm = self._get_float_param(
                "ROTATION_Z_MAX_EXTENSION_MM",
                DEFAULT_ROTATION_Z_MAX_EXTENSION_MM,
            )
            if z_position > maximum_z_mm:
                unsafe.append(
                    f"z_axis={z_position:.3f}mm exceeds maximum {maximum_z_mm:.3f}mm"
                )

        # The tool only clears the gantry uprights while X is inside the XRotation range;
        # ensure_safe_rotation_x_position moves it there before rotating.
        x_motor = None if before_x_motion else getattr(self, "_mx", None)
        if x_motor is not None:
            if (
                getattr(x_motor, "_is_homed", True) is False
                and allow_unhomed_x is False
            ):
                unsafe.append("x_axis is not homed")
            else:
                x_position = float(await x_motor.get_position())
                x_rotation = self._x_rotation()
                rotate_loc = x_rotation.shortest_trip_loc(x_position, self._rotate_loc())

                if x_rotation.can_rotate_at_x(x_position, rotate_loc) is False:
                    range_min_mm, range_max_mm = x_rotation.rotation_range(rotate_loc)
                    unsafe.append(
                        f"x_axis={x_position:.3f}mm is outside the rotation window "
                        f"{range_min_mm:.1f}-{range_max_mm:.1f}mm"
                    )

        if unsafe:
            raise RotationClearanceError(
                "Unsafe tool clearance for rotation: " + "; ".join(unsafe)
            )

    def _x_rotation(self) -> XRotation:
        params: MotorConfig = self._mx._params
        return XRotation(lower_lim_mm=float(params.lower_lim), lim_mm=float(params.lim))

    def _rotate_loc(self) -> RotateLoc:
        """Where rotate_loc makes every turn happen.

        Raises RotationClearanceError when the config has no rotate motor or leaves its
        rotate_loc unset; only an explicit "neither" allows a turn anywhere in the window.
        """
        try:
            loc = self._params.motors.by_name(MotorName.ROTATE).rotate_loc
            assert isinstance(loc, RotateLoc)
            return loc
        except (KeyError, AssertionError) as e:
            raise RotationClearanceError("Rotate motor required for rotate_loc") from e

    async def ensure_safe_rotation_x_position(
        self, *, allow_unhomed_x: bool = False, next_x_mm: float | None = None
    ) -> Optional[float]:
        """Move a homed X into the rotation window, or to the set rotate_loc; return the X to
        restore, or None. `next_x_mm` is where X goes after the turn, when not back.

        `allow_unhomed_x` is for a manual turn after an X crash: it trusts the unhomed X reading,
        but only to check the window. It never drives X on that reading, which reads 0 wherever
        the carriage stands after a drive power cycle.
        """
        x_motor = getattr(self, "_mx", None)

        if x_motor is None:
            return None

        if getattr(x_motor, "_is_homed", True) is False:
            if allow_unhomed_x is False:
                raise RotationClearanceError(
                    "Unsafe tool clearance for rotation: x_axis is not homed"
                )
            x_rotation = self._x_rotation()
            x_mm = float(await x_motor.get_position())
            rotate_loc = x_rotation.shortest_trip_loc(x_mm, self._rotate_loc())
            if x_rotation.can_rotate_at_x(x_mm, rotate_loc) is False:
                range_min_mm, range_max_mm = x_rotation.rotation_range(rotate_loc)
                raise RotationClearanceError(
                    f"Unsafe tool clearance for rotation: unhomed x_axis={x_mm:.3f}mm is outside "
                    f"the rotation window {range_min_mm:.1f}-{range_max_mm:.1f}mm"
                )
            return None

        current_x = await x_motor.get_position()
        turn_x_mm = self._turn_x_mm(float(current_x), next_x_mm)
        if turn_x_mm == float(current_x):
            return None

        if self._rotate_loc() != RotateLoc.NEITHER or getattr(self, "_fridge", None) is not None:
            # This drives X from anywhere on its travel, so a tool still out in a cell must be
            # refused before the move, not by the clearance check after it.
            await self._assert_rotation_clearance(before_x_motion=True)
        await x_motor.move_to_position(turn_x_mm)
        return current_x

    def _turn_x_mm(self, current_x_mm: float, next_x_mm: float | None = None) -> float:
        """Where X goes for a turn from `current_x_mm`; the same X when it can turn there."""
        x_rotation = self._x_rotation()
        rotate_loc = self._rotate_loc()
        if rotate_loc != RotateLoc.NEITHER:
            if x_rotation.can_rotate_at_x(current_x_mm, rotate_loc):
                return current_x_mm
            turn_x_mm, _ = x_rotation.rotation_range(
                x_rotation.shortest_trip_loc(current_x_mm, rotate_loc, next_x_mm)
            )
            return turn_x_mm

        window_min_mm, window_max_mm = x_rotation.rotation_range(RotateLoc.NEITHER)
        turn_x_mm = min(max(current_x_mm, window_min_mm), window_max_mm)
        fridge = getattr(self, "_fridge", None)
        return turn_x_mm if fridge is None else fridge.turn_x_mm(turn_x_mm)

    async def restore_safe_rotation_x_position(
        self, original_x: Optional[float]
    ) -> None:
        x_motor = getattr(self, "_mx", None)

        if original_x is None or x_motor is None:
            return

        # A rotate move that faulted or timed out leaves rotate unhomed at an unknown angle.
        rotate_motor = getattr(self, "_mr", None)
        is_angle_unknown = (
            rotate_motor is not None
            and getattr(rotate_motor, "_is_homed", True) is False
        )
        angle = None if is_angle_unknown else await self._rotation_off_x_pose()
        if is_angle_unknown or angle is not None:
            self._logger.warning(
                "Leaving X in the rotation window; the tool is off its front/back pose",
                extra={"rotate_deg": angle, "original_x_mm": original_x},
            )
            return

        await x_motor.move_to_position(original_x)

    async def _rotation_off_x_pose(self) -> Optional[float]:
        """The rotate angle when it is known and too far from front/back for X to move, else None.

        An unhomed rotate has no trustworthy angle; homing covers that case by homing X
        provisionally and re-homing it once the tool is straight.
        """
        rotate_motor = getattr(self, "_mr", None)
        if rotate_motor is None or getattr(rotate_motor, "_is_homed", True) is False:
            return None

        angle = float(await rotate_motor.get_position())
        for param in ("ROTATION_FRONT", "ROTATION_BACK"):
            target = await self.get_param(param)
            if (
                target is not None
                and abs(angle - float(target)) <= ROTATION_X_MOTION_TOLERANCE_DEG
            ):
                return None

        return angle

    async def _assert_rotation_allows_x_motion(
        self, target_mm: Optional[float]
    ) -> None:
        """X guard: a rotated tool clears the gantry uprights only inside the rotation window, so
        X may move there at any angle; anywhere else, and a home, needs the front/back pose."""
        if target_mm is not None and self._x_rotation().can_rotate_at_x(
            float(target_mm), RotateLoc.NEITHER
        ):
            return

        angle = await self._rotation_off_x_pose()
        if angle is not None:
            raise RotationClearanceError(
                f"Tool is rotated to {angle:.2f} deg; rotate it to the front or back position before moving X"
            )

    # ------------------------------------------------------------------ #
    #  Tool extension and retraction
    # ------------------------------------------------------------------ #

    async def _extend_axes(
        self,
        slide_ext: float,
        grip_ext: float,
        grip_rpm: int,
        grip_accel: int,
        *,
        loaded: bool,
    ) -> None:
        """Extend stage and Z. A tray that may carry an item reaches its stage pose before Z
        pushes it in, so no gap opens under the item; an empty tool or tray moves both at once."""
        if loaded:
            await self._ms.move_to_position(slide_ext)
            await self._mg.move_to_position(grip_ext, rpm=grip_rpm, accel=grip_accel)
            return
        await run_together(
            self._ms.move_to_position(slide_ext),
            self._mg.move_to_position(grip_ext, rpm=grip_rpm, accel=grip_accel),
        )

    async def extend(
        self,
        coordinate: Optional[c.AxisCoordinate] = None,
        *,
        loaded: bool = True,
    ) -> None:
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for extension")

        try:
            slide_ext = await self._get_shelf_slide_extension(coordinate)
            grip_ext = await self.get_param("Z_EXTENSION_PLACE")
            grip_rpm = await self.get_param("Z_MOVE_RPM")
            grip_accel = await self.get_param("Z_MOVE_ACCEL")

            if (
                slide_ext is None
                or grip_ext is None
                or grip_rpm is None
                or grip_accel is None
            ):
                raise ConfigError("Missing extension parameters")

            grip_ext = self._with_gripper_offset(grip_ext, coordinate)

            await self._ms.ready()
            await self._extend_axes(
                slide_ext, grip_ext, grip_rpm, grip_accel, loaded=loaded
            )

        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(f"Tool extension failed: {str(e)}") from e

    async def extend_IO(
        self, nudge_override: float | None = None, *, loaded: bool = True
    ) -> None:
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for IO extension")

        slide_ext = await self._get_io_box_stage_extension()
        stage_nudge = (
            nudge_override
            if nudge_override is not None
            else await self.get_param("STAGE_NUDGE")
        )
        grip_ext = await self.get_param("Z_EXTENSION_IO")
        grip_rpm = await self.get_param("Z_MOVE_RPM")
        grip_accel = await self.get_param("Z_MOVE_ACCEL")

        if (
            stage_nudge is None
            or grip_ext is None
            or grip_rpm is None
            or grip_accel is None
        ):
            raise ConfigError("Missing IO box extension parameters")

        self._warn_stage_target(slide_ext, "STAGE_EXTENSION_IO_BOX")
        self._warn_stage_target(
            slide_ext + stage_nudge, "STAGE_EXTENSION_IO_BOX + STAGE_NUDGE"
        )

        try:
            await self._ms.ready()
            await self._extend_axes(
                slide_ext, grip_ext, grip_rpm, grip_accel, loaded=loaded
            )
            await self._ms.move_to_position(slide_ext + stage_nudge)
        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(f"Tool IO extension failed: {str(e)}") from e

    async def extend_IO_multi_item(self, *, loaded: bool = True) -> None:
        """Extend to the multi-item tray pose in the IO box; trays need no stage nudge."""
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for IO extension")

        slide_ext = await self.get_param("STAGE_EXTENSION_IO_BOX_MULTI_ITEM")
        grip_ext = await self.get_param("Z_EXTENSION_IO_MULTI_ITEM")
        grip_rpm = await self.get_param("Z_MOVE_RPM")
        grip_accel = await self.get_param("Z_MOVE_ACCEL")

        if (
            slide_ext is None
            or grip_ext is None
            or grip_rpm is None
            or grip_accel is None
        ):
            raise ConfigError("Missing multi-item IO box extension parameters")

        self._warn_stage_target(slide_ext, "STAGE_EXTENSION_IO_BOX_MULTI_ITEM")

        try:
            await self._ms.ready()
            await self._extend_axes(
                slide_ext, grip_ext, grip_rpm, grip_accel, loaded=loaded
            )
        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(f"Tool multi-item IO extension failed: {str(e)}") from e

    async def extend_empty(
        self,
        coordinate: Optional[c.AxisCoordinate] = None,
    ) -> None:
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for empty extension")

        try:
            slide_ext = await self._get_shelf_slide_extension(coordinate)
            grip_ext = await self.get_param("Z_EXTENSION_PICK")
            grip_rpm = await self.get_param("Z_MOVE_RPM")
            grip_accel = await self.get_param("Z_MOVE_ACCEL")

            if (
                slide_ext is None
                or grip_ext is None
                or grip_rpm is None
                or grip_accel is None
            ):
                raise ConfigError("Missing extension parameters")

            grip_ext = self._with_gripper_offset(grip_ext, coordinate)

            await self._ms.ready()
            await self._extend_axes(
                slide_ext, grip_ext, grip_rpm, grip_accel, loaded=False
            )
        except Exception as e:
            await self._handle_fault(e)

            if isinstance(e, ConfigError):
                raise

            raise MovementError(f"Tool empty extension failed: {str(e)}") from e

    async def retract(self, *, loaded: bool = True) -> None:
        """Withdraw the gripped tray. A tray that may carry an item (`loaded`) leaves on Z
        before the stage moves: retracting both at once opens a gap between the tray and the
        shelf or IO box floor that the item can wedge into or fall through."""
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for retraction")

        try:
            await self._retract_to_configured_positions(together=not loaded)

        except Exception as e:
            await self._handle_fault(e)

            raise MovementError(f"Tool retraction failed: {str(e)}") from e

    async def retract_empty(
        self, *, stage_hold_mm: float = 0.0, trace: dict[str, Any] | None = None
    ) -> None:
        """Withdraw the empty tool, z and stage together; with `stage_hold_mm` the stage starts
        only once z is that far out of the cell. `trace` gets the hold applied (sh) and when
        the stage started (ss, monotonic)."""
        if self._mg is None or self._ms is None:
            raise MotorError(
                "Tool motors (z_axis, stage) required for empty retraction"
            )

        try:
            await self._retract_to_configured_positions(
                together=True, stage_hold_mm=stage_hold_mm, trace=trace
            )

        except Exception as e:
            await self._handle_fault(e)
            raise MovementError(f"Tool empty retraction failed: {str(e)}") from e
        if self._gs.holding is not True:
            self._clear_tray_latch()

    async def _retract_to_configured_positions(
        self,
        *,
        together: bool,
        stage_hold_mm: float = 0.0,
        trace: dict[str, Any] | None = None,
    ) -> None:
        if self._mg is None or self._ms is None:
            raise MotorError("Tool motors (z_axis, stage) required for retraction")

        grip_rpm = await self.get_param("Z_MOVE_RPM")
        grip_accel = await self.get_param("Z_MOVE_ACCEL")

        if grip_rpm is None or grip_accel is None:
            raise ConfigError("Missing gripper move speed")

        def z_retract() -> Awaitable[None]:
            return self._move_axis_to_retracted_position(
                self._mg,
                axis_name=MotorName.Z_AXIS,
                target_mm=self._get_float_param(
                    "Z_RETRACT_POSITION_MM", DEFAULT_Z_RETRACT_TARGET_MM
                ),
                maximum_mm=self._get_float_param(
                    "ROTATION_Z_MAX_EXTENSION_MM",
                    DEFAULT_ROTATION_Z_MAX_EXTENSION_MM,
                ),
                rpm=grip_rpm,
                accel=grip_accel,
            )

        def stage_retract() -> Awaitable[None]:
            if trace is not None:
                trace["ss"] = round(time.monotonic(), 4)
            return self._move_axis_to_retracted_position(
                self._ms,
                axis_name=MotorName.STAGE,
                target_mm=self._get_float_param(
                    "STAGE_RETRACT_POSITION_MM", DEFAULT_STAGE_RETRACT_TARGET_MM
                ),
                maximum_mm=self._get_float_param(
                    "ROTATION_STAGE_MAX_EXTENSION_MM",
                    DEFAULT_ROTATION_STAGE_MAX_EXTENSION_MM,
                ),
            )

        z_start = getattr(self._mg, "_cur_pos", None)
        held = together and stage_hold_mm > 0 and isinstance(z_start, (int, float))
        if trace is not None:
            trace["sh"] = float(stage_hold_mm) if held else 0.0
        if held:
            z_task = asyncio.ensure_future(z_retract())

            async def stage_after_hold() -> None:
                if await self._wait_z_withdrawn(z_task, z_start, stage_hold_mm):
                    await stage_retract()

            await run_together(z_task, stage_after_hold())
        elif together:
            await run_together(z_retract(), stage_retract())
        else:
            await z_retract()
            await stage_retract()
        await self._ms.idle()

    async def _wait_z_withdrawn(
        self, z_task: asyncio.Future[Any], z_start: float, hold_mm: float
    ) -> bool:
        """Until z is `hold_mm` from where it started, by the position its own wait loop caches
        (no bus read), or its retract ended: True to start the stage, False when z failed and
        the stage must stay where it is."""
        while not z_task.done():
            position = getattr(self._mg, "_cur_pos", None)
            if (
                isinstance(position, (int, float))
                and abs(z_start - position) >= hold_mm
            ):
                return True
            await asyncio.sleep(STAGE_HOLD_POLL_S)
        return not z_task.cancelled() and z_task.exception() is None

    async def is_fully_retracted(self, *, tolerance_mm: float = 1.0) -> bool:
        """Return whether stage and Z are at their configured retract targets."""
        if self._mg is None or self._ms is None:
            return False

        try:
            z_homed = self._mg.is_homed()
            stage_homed = self._ms.is_homed()
            if z_homed is not True or stage_homed is not True:
                return False

            z_position, stage_position = await asyncio.gather(
                self._mg.get_position(),
                self._ms.get_position(),
            )
        except Exception:
            return False

        z_target = self._get_float_param(
            "Z_RETRACT_POSITION_MM", DEFAULT_Z_RETRACT_TARGET_MM
        )
        stage_target = self._get_float_param(
            "STAGE_RETRACT_POSITION_MM",
            DEFAULT_STAGE_RETRACT_TARGET_MM,
        )
        return (
            float(z_position) <= z_target + tolerance_mm
            and float(stage_position) <= stage_target + tolerance_mm
        )

    def _with_gripper_offset(
        self, value: float, coordinate: Optional[c.AxisCoordinate]
    ) -> float:
        if coordinate is None:
            return value

        return value + getattr(coordinate, "z_offset", 0.0)

    def _warn_stage_target(self, value: float, label: str) -> None:
        if self._ms is None:
            return

        limit = self._ms._params.lim

        if value < 0 or value > limit:
            self._logger.warning(
                "Stage target will be clamped to motor limits",
                extra={"label": label, "requested_mm": value, "limit_mm": limit},
            )

    async def _get_io_box_stage_extension(self) -> float:
        ext = await self.get_param("STAGE_EXTENSION_IO_BOX")

        if ext is None:
            raise ConfigError("Missing STAGE_EXTENSION_IO_BOX parameter")

        return ext

    async def _get_shelf_slide_extension(
        self, coordinate: Optional[c.AxisCoordinate]
    ) -> float:
        front_ext = await self.get_param("STAGE_EXTENSION_SHELF_FRONT")
        back_ext = await self.get_param("STAGE_EXTENSION_SHELF_BACK")

        if front_ext is None or back_ext is None:
            raise ConfigError("Missing STAGE_EXTENSION_SHELF_FRONT/BACK parameters")

        self._warn_stage_target(front_ext, "STAGE_EXTENSION_SHELF_FRONT")
        self._warn_stage_target(back_ext, "STAGE_EXTENSION_SHELF_BACK")

        if coordinate is None:
            return front_ext

        return front_ext if coordinate.s == 0 else back_ext

    async def _move_axis_to_retracted_position(
        self,
        motor: Motor,
        *,
        axis_name: str,
        target_mm: float,
        maximum_mm: float,
        rpm: int | None = None,
        accel: int | None = None,
    ) -> None:
        move_error: BaseException | None = None
        if self._is_axis_homed(motor) is False:
            # An unhomed axis reads 0 wherever it stands: a move to the retract target could drive
            # it further out and then pass the clearance check. Only a home retracts it.
            move_error = MovementError(f"{axis_name} is not homed")
        else:
            try:
                if rpm is None and accel is None:
                    await motor.move_to_position(target_mm)
                else:
                    await motor.move_to_position(target_mm, rpm=rpm, accel=accel)
            except (GripVerificationError, MotionInvariantError):
                # An invariant trip stopped the tool on purpose; homing now would drag the tray.
                raise
            except Exception as error:
                move_error = error

        if move_error is None:
            position_mm = await self._read_trusted_position(motor)
            if position_mm <= maximum_mm:
                return
            move_error = MovementError(
                f"{axis_name} retract stopped outside rotation clearance "
                f"({position_mm:.3f} > {maximum_mm:.3f})"
            )

        if await self.may_hold_tray() is True:
            # A snagged tray is exactly the case a recovery home would drag along.
            raise MovementError(
                f"{axis_name} retract failed with a tray possibly held; not homing: {move_error}"
            ) from move_error

        self._logger.warning(
            "%s retract failed clearance verification; homing as recovery",
            axis_name,
            extra={"error": str(move_error)},
        )

        try:
            await motor.clear_alarm()
        except Exception as clear_error:
            self._logger.warning(
                "Failed to clear %s alarm before retract recovery home",
                axis_name,
                extra={"error": str(clear_error)},
                exc_info=clear_error,
            )

        await motor.home()
        position_mm = await self._read_trusted_position(motor)

        if position_mm > maximum_mm:
            raise MovementError(
                f"{axis_name} retract recovery home left axis outside rotation clearance "
                f"({position_mm:.3f} > {maximum_mm:.3f})"
            ) from move_error

    # ------------------------------------------------------------------ #
    #  Homing
    # ------------------------------------------------------------------ #

    async def _home_rotate_sequence(self) -> None:
        if self._mr is None:
            return

        rotate_motor = self._mr
        turn_x_mm = None

        if self._mx is not None:
            # Z and the stage must be clear before X moves sideways, homed or not.
            await self._assert_rotation_clearance(before_x_motion=True)
            # The clearance move below is in X coordinates; after a power cycle the drive
            # reads 0 wherever the carriage stands, so X must be homed before it moves. With the
            # tool at an unknown angle that home can stop on a gantry upright short of the limit
            # switch, so it is provisional and X homes again, verified, once the tool is straight.
            # A home that is still provisional from an earlier call is verified the same way.
            if getattr(self._mx, "_is_homed", True) is False:
                await self._mx.home(provisional=True)

            if getattr(self, "_fridge", None) is not None:
                turn_x_mm = self._turn_x_mm(float(await self._mx.get_position()))

        did_extend_stage = False
        try:
            # Before X moves: a tool stopped mid-turn may be resting against the closed door.
            async with self.fridge_door_open_for_turn(None, x_mm=turn_x_mm):
                original_x = await self.ensure_safe_rotation_x_position()
                try:
                    did_extend_stage = await self.ensure_safe_rotation_stage_extension()
                    await rotate_motor.home()
                    await self.rotate_to_home_orientation(
                        should_ensure_safe_stage_extension=False,
                        should_ensure_safe_x_position=False,
                    )
                finally:
                    await self.restore_safe_rotation_x_position(original_x)
        except Exception:
            # The stage extension may have run before the failure (its own clearance check raises
            # after extending), so a configured extension is retracted whatever the outcome.
            if self._ms is not None and (
                did_extend_stage is True
                or getattr(
                    self._ms._params, "rotation_safe_stage_extension_enabled", False
                )
                is True
            ):
                try:
                    await self._ms.home()
                except Exception as retract_error:
                    self._emit_init(MotorName.STAGE, "failed", "home", code="homing_failed")
                    self._logger.warning(
                        "Stage retract after a failed rotation home failed",
                        exc_info=retract_error,
                    )
            raise

        if did_extend_stage is True and self._ms is not None:
            await self._ms.home()

        if (
            self._mx is not None
            and getattr(self._mx, "_is_home_provisional", False) is True
        ):
            await self._mx.home()

    async def _straighten_rotate_before_x_home(self) -> None:
        if await self._rotation_off_x_pose() is None:
            return

        # The turn may extend the stage; homing it again retracts it.
        if await self.rotate_to_home_orientation() is True and self._ms is not None:
            await self._ms.home()

    async def _home_sequence(
        self,
        isolate: bool = False,
        failed_config_motors: Optional[List[Motor]] = None,
        y_pre_home_clearance_mm: Optional[float] = None,
        axes: Optional[Sequence[str]] = None,
    ) -> None:
        failed_config_motors = failed_config_motors or []
        failed_home_motors: List[Motor] = []

        def should_home(axis: str) -> bool:
            return axes is None or axis in axes

        # X homes around rotate. A first, provisional home only gives the rotate clearance move
        # real coordinates (after a power loss the drive reads 0 wherever the carriage stands);
        # with the tool at an unknown angle it can stop on a gantry upright short of the hard
        # stop. It runs even when X is homed, since a stale _is_homed (drive power dropped after an
        # emergency stop) leaves wrong coordinates; the X guard refuses it for a homed X with the
        # tool rotated, so the tool is straightened first. The rotate sequence then re-homes X
        # verified with the tool straight, which sets the zero every later move uses.
        will_home_rotate = should_home(MotorName.ROTATE) and self._mr is not None
        for motor, axis in (
            (self._mg, MotorName.Z_AXIS),
            (self._ms, MotorName.STAGE),
            (self._mx, MotorName.X_AXIS),
        ):
            if motor is None or should_home(axis) is False:
                continue
            provisional = axis == MotorName.X_AXIS and will_home_rotate
            if provisional is True and getattr(motor, "_is_homed", False) is True:
                # The X guard refuses even a provisional home of a homed X while the tool is off
                # its front/back pose (e.g. after an abort); straighten the tool first. Isolated
                # startup homing never gets here: a fresh Robot has X unhomed.
                await self._straighten_rotate_before_x_home()
            if isolate is True:
                if (
                    await self._home_step_isolated(
                        motor, axis, failed_config_motors, provisional=provisional
                    )
                    is False
                ):
                    failed_home_motors.append(motor)
            else:
                await motor.home(provisional=provisional)

        # The rotate sequence re-homes the provisional X itself, verified.
        if should_home(MotorName.ROTATE):
            if isolate is True:
                await self._home_rotate_isolated(
                    failed_config_motors, failed_home_motors
                )
            elif self._mr is not None:
                await self._home_rotate_sequence()

        if should_home(MotorName.Y_AXIS) and self._my is not None:
            if isolate is True and any(
                self._did_motor_configure_fail(motor, failed_config_motors) is True
                or any(
                    failed_home_motor is motor
                    for failed_home_motor in failed_home_motors
                )
                for motor in (self._mg, self._ms)
            ):
                # Y would travel past a stage or Z that may still be extended.
                self._emit_init(
                    MotorName.Y_AXIS, "failed", "home", code="z_stage_home_required"
                )
            elif isolate is True:
                await self._home_step_isolated(
                    self._my,
                    MotorName.Y_AXIS,
                    failed_config_motors,
                    pre_home_clearance_mm=y_pre_home_clearance_mm,
                )
            elif y_pre_home_clearance_mm is None:
                await self._my.home()
            else:
                await self._my.home(
                    pre_home_clearance_mm=y_pre_home_clearance_mm,
                    skip_pre_home_approach=True,
                    homing_peak_current=Y_STARTUP_HOME_PEAK_CURRENT,
                )

    def _did_motor_configure_fail(
        self, motor: Optional[Motor], failed_config_motors: List[Motor]
    ) -> bool:
        if motor is None:
            return False
        return any(failed_motor is motor for failed_motor in failed_config_motors)

    async def _home_step_isolated(
        self,
        motor: Optional[Motor],
        axis: str,
        failed_config_motors: List[Motor],
        pre_home_clearance_mm: Optional[float] = None,
        provisional: bool = False,
    ) -> bool:
        if motor is None:
            return True
        if self._did_motor_configure_fail(motor, failed_config_motors) is True:
            return True
        try:
            if pre_home_clearance_mm is None:
                await motor.home(provisional=provisional)
            else:
                await motor.home(
                    pre_home_clearance_mm=pre_home_clearance_mm,
                    skip_pre_home_approach=True,
                    homing_peak_current=Y_STARTUP_HOME_PEAK_CURRENT,
                )
            return True
        except Exception as e:
            self._logger.warning("init home step failed: %s", e, exc_info=e)
            if isinstance(e, YAxisClearanceError) and motor is self._my:
                self._emit_init(axis, "failed", "home", code="z_stage_home_required")
            elif getattr(motor, "_init_failure_reported", False) is not True:
                # The motion guard raised before home() reported anything; without a failed
                # event startup would leave the axis owing no home and report ready.
                self._emit_init(axis, "failed", "home", code="homing_failed")
            return False

    async def _home_rotate_isolated(
        self,
        failed_config_motors: List[Motor],
        failed_home_motors: Optional[List[Motor]] = None,
    ) -> bool:
        if self._mr is None:
            return False
        if self._did_motor_configure_fail(self._mr, failed_config_motors) is True:
            return False
        if failed_home_motors is None:
            failed_home_motors = []
        if any(
            self._did_motor_configure_fail(motor, failed_config_motors) is True
            or any(
                failed_home_motor is motor for failed_home_motor in failed_home_motors
            )
            for motor in (self._mx, self._ms)
        ):
            self._emit_init(MotorName.ROTATE, "failed", "home", code="x_stage_home_required")
            return False
        try:
            await self._home_rotate_sequence()
            return True
        except Exception as e:
            if self._ms is not None and getattr(self._ms, "_is_homed", True) is False:
                failed_home_motors.append(self._ms)
            self._emit_init(MotorName.ROTATE, "failed", "home", code="homing_obstructed")
            self._logger.warning("init rotate home failed: %s", e, exc_info=e)
            return False

    async def home(
        self,
        isolate: bool = False,
        failed_config_motors: Optional[List[Motor]] = None,
        y_pre_home_clearance_mm: Optional[float] = None,
        axes: Optional[Sequence[str]] = None,
    ) -> None:
        self.clear_motion_trip()
        if isolate is False:
            try:
                await self._home_sequence(
                    y_pre_home_clearance_mm=y_pre_home_clearance_mm,
                    axes=axes,
                )
            except Exception as e:
                await self._handle_fault(e)

                raise MotorError(f"Failed to home tool: {str(e)}") from e
            return

        failed_config_motors = failed_config_motors or []

        await self._home_sequence(
            isolate=True,
            failed_config_motors=failed_config_motors,
            y_pre_home_clearance_mm=y_pre_home_clearance_mm,
        )

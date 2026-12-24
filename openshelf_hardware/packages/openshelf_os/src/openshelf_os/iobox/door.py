import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from hardware.controller import SharedModbusController as Controller
from hardware.exceptions import MotorError as HardwareMotorError
from hardware.motor import Motor

import openshelf_os.common as c
from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import IOBoxError, IODoorClearanceError, MotorError

LOG = logging.getLogger(__name__)

DOOR_HOME_LIMIT_PIN = "io_lim_min"
DOOR_LIMIT_ALARM_CODE = 32
DOOR_HOME_VERIFY_TOLERANCE_MM = 1.0
DOOR_ZERO_POSITION_TOLERANCE_MM = 0.01
# The door seek trips alarm 32 on its stop ~0.13 s after io_lim_min engages (lb4a-3, home_rpm
# 100), then answers nothing for ~0.45 s. Polling through that held the shared motor bus 0.45 s,
# or 2 s when the drive dropped the frame, at the end of every IO cycle while Z carried a tray.
DOOR_HOME_TRIP_HOLD_S = 0.8


def create_door_motor(
    controller: Controller, motors: c.Motors, safety, gpio=None
) -> Motor | None:
    """The door motor, or None when config leaves it out or disables it."""
    try:
        cfg = motors.by_name(MotorName.DOOR)
    except KeyError:
        LOG.info("Motor '%s' not found in config; skipping", MotorName.DOOR)
        return None

    if cfg.enabled is False:
        LOG.info("Motor '%s' disabled via config; skipping", MotorName.DOOR)
        return None

    home_limit_input = None
    if cfg.limit_switches_enabled is False:
        LOG.info(
            "Motor '%s' limit switches disabled via config; skipping home limit switch '%s'",
            MotorName.DOOR,
            DOOR_HOME_LIMIT_PIN,
        )
    elif gpio is not None and gpio.has_pin(DOOR_HOME_LIMIT_PIN):
        home_limit_input = gpio.input(DOOR_HOME_LIMIT_PIN)

    return Motor(
        controller,
        cfg,
        safety,
        home_limit_input=home_limit_input,
        home_trip_hold_s=DOOR_HOME_TRIP_HOLD_S,
    )


@dataclass(frozen=True)
class DoorTuning:
    """Fixed thresholds for reading and recovering the door."""

    # Position above which the door counts as open.
    open_threshold_mm: float = 5.0
    # How long a new open/closed reading must hold before it is believed; 0 believes it at once.
    debounce_s: float = 0.0
    # Unforced reads closer together than this return the cached state.
    min_refresh_s: float = 0.2
    # Consecutive out-of-range readings before the door is re-homed.
    max_bad_readings: int = 5
    # Any reading above this is a garbage counter value.
    max_position_mm: float = 1000.0
    # A recovery home must read within this of zero.
    home_verify_tolerance_mm: float = DOOR_HOME_VERIFY_TOLERANCE_MM
    # How far below zero a closed door may read; the door's home_zero_tolerance_mm can widen it.
    zero_position_tolerance_mm: float = DOOR_ZERO_POSITION_TOLERANCE_MM

    @classmethod
    def from_params(cls, params: c.IOBlock) -> "DoorTuning":
        curtain_cfg = getattr(params, "curtain", None)
        return cls(
            open_threshold_mm=getattr(curtain_cfg, "door_open_threshold_mm", 5.0),
            debounce_s=getattr(curtain_cfg, "door_debounce_s", 0.0),
        )


@dataclass
class DoorReading:
    """What the door state poll believes, and the bookkeeping behind it."""

    # True open, False closed, None never read.
    open: bool | None = None
    last_read_at: float | None = None
    # A new state seen but not yet held for debounce_s.
    candidate_state: bool | None = None
    candidate_since: float | None = None
    bad_reading_count: int = 0
    # Set when the curtain blocks, so the next refresh reads the door however recent the last read.
    force_refresh_on_block: bool = False

    def clear_candidate(self) -> None:
        self.candidate_state = None
        self.candidate_since = None

    def mark_closed_after_home(self) -> None:
        """Record the known physical door position after a successful home."""
        self.open = False
        self.clear_candidate()
        self.bad_reading_count = 0

    def mark_open_while_unhomed(self) -> None:
        """Without trusted coordinates the door counts as open, so the light curtain guards it."""
        self.open = True
        self.clear_candidate()


@dataclass
class DoorBypass:
    """Operator bypasses that let the door open with the light curtain blocked."""

    safety_guard: bool = False
    light_curtain: bool = False

    def active(self) -> bool:
        return self.safety_guard or self.light_curtain


class IODoor:
    """The IO box door: its motor, motion lock, cached open/closed state and recovery.

    `motor` is None when the door motor is missing or disabled in config; every motion then
    raises IOBoxError and state reads return the cached value.
    """

    def __init__(
        self,
        motor: Motor | None,
        params: c.IOBlock,
        *,
        curtain_blocked: Callable[[], bool | None],
        on_fault: Callable[[], None],
    ) -> None:
        self.motor = motor
        self._params = params
        # The light curtain lives on the IO box; the door reads it before it moves.
        self._curtain_blocked = curtain_blocked
        # Marks the IO box in error when an open, close or home fails.
        self._on_fault = on_fault

        self._tuning = DoorTuning.from_params(params)
        self._reading = DoorReading()
        self._bypass = DoorBypass()
        self._motion_lock = asyncio.Lock()
        self._lock_handed_off = False
        # Called with each door reading (None for a failed one) while the tool is in the IO box.
        self._hold_watch: Callable[[float | None], None] | None = None
        # (unhomed axes, extended axes) of the tool axes the door must clear; None skips the check.
        self._tool_clearance_problems: (
            Callable[[], Awaitable[tuple[list[str], list[str]]]] | None
        ) = None
        # Set when the end-of-cycle door home fails, so the next cycle homes before it moves an item.
        self._home_pending = False

    def reload_parameters(self, params: c.IOBlock) -> None:
        self._params = params
        if self.motor is not None:
            try:
                self.motor._params = params.motors.by_name(MotorName.DOOR)
            except KeyError:
                LOG.warning("Door motor missing while reloading IO parameters")

    @property
    def safety_guard_bypassed(self) -> bool:
        return self._bypass.safety_guard

    def set_safety_guard_bypassed(self, enabled: bool) -> None:
        self._bypass.safety_guard = enabled

    def set_light_curtain_bypassed(self, enabled: bool) -> None:
        self._bypass.light_curtain = enabled

    def note_curtain_blocked(self) -> None:
        """The curtain just blocked: force the next state refresh to read the door."""
        self._reading.force_refresh_on_block = True

    def set_tool_clearance_check(
        self, problems: Callable[[], Awaitable[tuple[list[str], list[str]]]] | None
    ) -> None:
        self._tool_clearance_problems = problems
        if self.motor is not None:
            self.motor.set_motion_guard(
                None if problems is None else self._motion_guard
            )

    async def _motion_guard(self, target_mm: float | None) -> None:
        """The door motor's own guard: every move and home, whoever drives it (debug and calibration
        routes included), is refused unless the tool is verified clear. It reruns after a safety wait.
        """
        await self._require_tool_clear("home" if target_mm is None else "move")

    async def _require_tool_clear(self, operation: str) -> None:
        """Refuse door motion unless stage and Z are verified retracted, as the fridge door does:
        the door could close onto an extended tool. A failed read refuses too."""
        problems_check = self._tool_clearance_problems
        if problems_check is None:
            return
        try:
            unhomed, extended = await problems_check()
        except Exception as exc:
            raise IODoorClearanceError(
                f"IO door {operation} refused: tool position unread"
            ) from exc
        problems = [f"{axis} is not homed" for axis in unhomed] + extended
        if problems:
            raise IODoorClearanceError(
                f"IO door {operation} refused: " + "; ".join(problems)
            )

    @contextlib.asynccontextmanager
    async def held_for_tool(
        self,
        watch: Callable[[float | None], None] | None = None,
        *,
        handoff: bool = False,
    ) -> AsyncIterator[None]:
        """Hold the door motion lock while the tool works inside the IO box, so the poller's
        bad-reading recovery defers instead of homing (closing) the door onto it. close and
        home take the same lock, so the hold ends before either runs, faults included.
        `handoff` takes over the lock open(hold_for_tool=True) left held.
        `watch` hears every door reading of the poll meanwhile (None for a failed read).
        """
        if handoff:
            if self._lock_handed_off is False:
                raise IOBoxError("The door lock was not left held by open_door")
            self._lock_handed_off = False
        else:
            await self._motion_lock.acquire()
        try:
            self._hold_watch = watch
            try:
                yield
            finally:
                self._hold_watch = None
        finally:
            self._motion_lock.release()

    def open_target_mm(self) -> float:
        return float(self._params.motors.by_name(MotorName.DOOR).lim)

    def _is_motion_safety_explicitly_clear(self) -> bool:
        if self._curtain_blocked() is not False or self.motor is None:
            return False

        safety = getattr(self.motor, "_safety", None)
        if safety is None:
            return False

        try:
            return safety.blocked is False
        except Exception:
            return False

    async def _is_recoverable_move_fault(self, exc: HardwareMotorError) -> bool:
        if self._is_motion_safety_explicitly_clear() is False:
            return False

        fault_context = getattr(exc, "fault_context", None)

        if not isinstance(fault_context, dict):
            return False

        if not all(
            fault_context.get(field) is False
            for field in ("stall_detected", "no_progress", "safety_blocked")
        ):
            return False

        if "alarm_code" not in fault_context:
            return False

        alarm_code = fault_context["alarm_code"]
        if alarm_code is not None:
            return alarm_code == DOOR_LIMIT_ALARM_CODE

        if self.motor is None:
            return False

        try:
            alarm_code = await self.motor.get_param("Current alarm")
        except Exception as alarm_exc:
            LOG.warning(
                "Could not classify door movement fault for retry: %s",
                alarm_exc,
                exc_info=alarm_exc,
            )
            return False

        return (
            alarm_code == DOOR_LIMIT_ALARM_CODE
            and self._is_motion_safety_explicitly_clear()
        )

    async def _verify_homed(self) -> None:
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        position_mm = await self.motor.get_position()
        tolerance_mm = self._tuning.home_verify_tolerance_mm

        if position_mm is None or abs(position_mm) > tolerance_mm:
            raise HardwareMotorError(
                "Door recovery homing did not establish a valid zero position "
                f"(position={position_mm}, tolerance={tolerance_mm})"
            )

    async def _move_with_retry(
        self,
        target_mm: float,
        *,
        operation: str,
        rpm: int | None = None,
    ) -> None:
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        try:
            await self.motor.move_to_position(target_mm, rpm=rpm)
            return
        except HardwareMotorError as exc:
            if await self._is_recoverable_move_fault(exc) is False:
                raise

            LOG.warning(
                "Recoverable door limit alarm; homing before one movement retry",
                extra={
                    "operation": operation,
                    "target_mm": target_mm,
                    "alarm_code": DOOR_LIMIT_ALARM_CODE,
                },
            )

            if self._is_motion_safety_explicitly_clear() is False:
                raise exc

            await self._home_and_cache_closed()
            await self._verify_homed()

            LOG.info(
                "Retrying door movement after successful recovery home",
                extra={"operation": operation, "target_mm": target_mm},
            )
            await self.motor.move_to_position(target_mm, rpm=rpm)

    async def open(self, *, hold_for_tool: bool = False) -> None:
        """Open the door. With hold_for_tool the door motion lock stays held on success, so the
        poller's bad-reading recovery cannot home the door shut before the tool goes in; the
        caller then enters held_for_tool(handoff=True) or calls release_hold()."""
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        keep_lock = False
        try:
            await self._motion_lock.acquire()
            try:
                while self._curtain_blocked() and self._bypass.active() is False:
                    await asyncio.sleep(0.05)

                await self._home_if_unhomed()
                await self._move_with_retry(
                    self._params.motors.by_name(MotorName.DOOR).lim,
                    operation="open",
                )
                await self.refresh_state(force=True)
                keep_lock = hold_for_tool
            finally:
                if keep_lock:
                    self._lock_handed_off = True
                else:
                    self._motion_lock.release()
        except Exception as e:
            self._on_fault()

            if isinstance(e, IOBoxError):
                raise

            raise MotorError(f"Failed to open door{self._motor_ref()}: {e!s}") from e

    def release_hold(self) -> None:
        """Release the lock open(hold_for_tool=True) left held; a no-op when it is not held."""
        if self._lock_handed_off:
            self._lock_handed_off = False
            self._motion_lock.release()

    async def close(self) -> None:
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        try:
            async with self._motion_lock:
                door_cfg = self._params.motors.by_name(MotorName.DOOR)
                await self._home_if_unhomed()
                await self._move_with_retry(
                    door_cfg.lower_lim,
                    operation="close",
                    rpm=door_cfg.ret_rpm,
                )
                await self.refresh_state(force=True)
        except Exception as e:
            self._on_fault()

            if isinstance(e, IOBoxError):
                raise

            raise MotorError(f"Failed to close door{self._motor_ref()}: {e!s}") from e

    async def move_with_temporary_config(
        self, params: c.Motor, target_mm: float
    ) -> None:
        """Move the door to target_mm under `params` (calibration trial limits), under the door
        lock, then restore the configured parameters and refresh the door state."""
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        async with self._motion_lock:
            original = self.motor._params
            self.motor._params = params
            try:
                await self.motor.move_to_position(target_mm)
            finally:
                self.motor._params = original
        await self.refresh_state(force=True)

    def _motor_ref(self) -> str:
        """ " (motor <id>)" for a failure message: the worker marks the axis a fault names
        needs-home, and without it a door fault would mark every axis."""
        motor_id = getattr(self.motor, "_motor_id", None)
        return "" if motor_id is None else f" (motor {motor_id})"

    def _observe_held(self, position_mm: float | None) -> None:
        watch = self._hold_watch
        if watch is not None:
            watch(position_mm)

    async def _home_if_unhomed(self) -> None:
        """Home a door that lost its coordinates before moving it to a position, under the door
        lock: a positional move on a counter nothing vouches for can drive it into an end stop.
        """
        if self.motor.is_homed() is not True:
            await self._home_and_cache_closed()

    async def home(self) -> None:
        if self.motor is None:
            LOG.info("Door motor not configured; skipping home")
            return

        # Pending until the home completes, so a home cancelled mid-way is redone next cycle.
        self._home_pending = True
        try:
            async with self._motion_lock:
                # An unhomed drive counts from wherever power-up found the door, so a
                # positional close could drive it into the open end stop instead.
                if not self._curtain_blocked() and self.motor.is_homed() is True:
                    door_cfg = self._params.motors.by_name(MotorName.DOOR)
                    await self._move_with_retry(
                        door_cfg.lower_lim,
                        operation="pre_home_close",
                        rpm=door_cfg.ret_rpm,
                    )
                await self._home_and_cache_closed()
                await self.refresh_state(force=True)
                # The forced refresh is diagnostic only: a completed home is
                # authoritative even if the immediately following read is stale.
                self._reading.mark_closed_after_home()
                self._home_pending = False

        except Exception as e:
            self._on_fault()

            if isinstance(e, IOBoxError):
                raise

            raise MotorError(f"Failed to home door{self._motor_ref()}: {e!s}") from e

    async def home_after_cycle(self) -> bool:
        """Re-home the closed door at the end of an IO cycle without failing the cycle.

        The item is already on its shelf by then, so failing the command would leave the
        inventory saying it never arrived. A failed home is deferred to the next cycle.
        """
        try:
            await self.home()
            return True
        except Exception as exc:
            LOG.warning(
                "Door home after IO cycle failed; homing before the next cycle",
                extra={"error": str(exc)},
                exc_info=exc,
            )
            return False

    async def ensure_homed(self) -> None:
        """Finish a deferred door home before an IO cycle moves any item."""
        if self._home_pending is True:
            await self.home()

    async def _home_and_cache_closed(self) -> None:
        """Home the door and record its authoritative closed state on success."""
        if self.motor is None:
            raise IOBoxError("Door motor not configured or disabled")

        # The fast approach also targets coordinates an unhomed drive cannot vouch for.
        await self.motor.home(skip_pre_home_approach=self.motor.is_homed() is not True)
        self._reading.mark_closed_after_home()

    def get_state(self) -> bool | None:
        """True open, False closed, None never read."""
        return self._reading.open

    async def stop(self) -> None:
        if self.motor is not None:
            await self.motor.stop()

    def _zero_clamp_mm(self) -> float:
        """How far below zero a closed door may read.

        A torque-homed door springs back off its stop (lb2-3 reads -0.44 mm), and the door's
        home_zero_tolerance_mm already accepts that as a good home; counting it as a bad
        reading re-homed the door every few seconds, onto the same reading.
        """
        home_tolerance_mm = 0.0
        try:
            door_cfg = self._params.motors.by_name(MotorName.DOOR)
            home_tolerance_mm = float(
                getattr(door_cfg, "home_zero_tolerance_mm", 0.0) or 0.0
            )
        except Exception:
            pass
        return max(self._tuning.zero_position_tolerance_mm, home_tolerance_mm)

    def _normalize_position(self, position_mm: float) -> float:
        tolerance_mm = self._zero_clamp_mm()
        if -tolerance_mm <= position_mm < 0:
            return 0.0

        return position_mm

    def _is_position_out_of_range(self, position_mm: float, door_limit: float) -> bool:
        return (
            position_mm < 0
            or position_mm > door_limit * 1.5
            or position_mm > self._tuning.max_position_mm
        )

    async def _handle_bad_reading(
        self, position_mm: float, door_limit: float, now: float
    ) -> float | None:
        """Count an out-of-range reading; return a valid recovered position, else None."""
        is_homing = getattr(self.motor, "is_homing", None)
        if (
            callable(is_homing)
            and not asyncio.iscoroutinefunction(is_homing)
            and is_homing() is True
        ):
            # During a homing seek the drive's raw counter climbs past door_limit until it
            # zeroes on the stop; ignore those transient readings instead of triggering recovery.
            self._reading.last_read_at = now
            return None

        self._reading.last_read_at = now
        self._reading.bad_reading_count += 1

        LOG.warning(
            "Door position out of range; using cached state",
            extra={
                "position_mm": position_mm,
                "door_limit": door_limit,
                "cached_open": self._reading.open,
                "bad_reading_count": self._reading.bad_reading_count,
            },
        )

        if self._reading.bad_reading_count < self._tuning.max_bad_readings:
            return None

        if self._motion_lock.locked():
            LOG.warning(
                "Deferring bad-reading door recovery while a door motion is active",
                extra={"bad_reading_count": self._reading.bad_reading_count},
            )
            return None

        LOG.warning(
            "Too many bad door readings; attempting door motor recovery",
            extra={"bad_reading_count": self._reading.bad_reading_count},
        )

        await self._motion_lock.acquire()
        try:
            recovery_position_mm = await self.motor.get_position()
            recovery_position_valid = recovery_position_mm is not None

            if recovery_position_valid:
                position_mm = recovery_position_mm
                position_mm = self._normalize_position(position_mm)
                recovery_position_valid = not self._is_position_out_of_range(
                    position_mm,
                    door_limit,
                )

            if recovery_position_valid:
                self._reading.bad_reading_count = 0
                LOG.info(
                    "Door position recovered before homing; skipping recovery home",
                    extra={"position_mm": position_mm},
                )
                return position_mm
            else:
                # The readings stayed out of range and the re-read did not fix them, so the door
                # has no coordinates. Dropping them makes the home seek directly instead of
                # approaching a target on the rejected counter, and if the home fails the door
                # reads open (the light curtain keeps guarding it), the poll stops retrying, and
                # the next door move homes it first.
                self.motor.invalidate_position()
                self._reading.mark_open_while_unhomed()
                # Homing closes the door; the door motor's guard refuses it onto a tool not verified
                # out of the box. Refused, the door stays unhomed and reads open until the next door
                # move homes it.
                await self._home_and_cache_closed()
                LOG.info("Door motor homed successfully after bad readings")
        except Exception as home_exc:
            LOG.error("Door motor recovery failed: %s", home_exc, exc_info=home_exc)
        finally:
            self._motion_lock.release()

        return None

    async def refresh_state(self, *, force: bool = False) -> bool | None:
        if self.motor is None:
            return self._reading.open

        # The door only sits in a busy window while stationary (0x1122 is written before the
        # home trigger and after the zero), so the cache is current. Reading would sleep out
        # the window under the worker's safety-guard lock, forced or not; a pending forced
        # refresh stays pending.
        if self.motor.is_bus_busy():
            return self._reading.open

        # Without a home the position is relative to wherever the door sat at power-up, so it
        # cannot show the door closed; report it open so the light curtain keeps guarding it.
        if self.motor.is_homed() is not True:
            if self._reading.open is not True:
                LOG.info("Door not homed; treating it as open")
            self._reading.mark_open_while_unhomed()
            return True

        if self._reading.force_refresh_on_block:
            LOG.debug("Forcing door refresh after curtain block")
            force = True
            self._reading.force_refresh_on_block = False

        now = time.monotonic()

        if (
            not force
            and self._reading.last_read_at is not None
            and now - self._reading.last_read_at < self._tuning.min_refresh_s
        ):
            return self._reading.open

        try:
            position_mm = await self.motor.get_position()
        except Exception as exc:
            self._reading.last_read_at = now
            LOG.debug("Door position read failed: %s", exc)
            self._observe_held(None)

            return self._reading.open

        if position_mm is None:
            self._observe_held(None)
            self._reading.last_read_at = now
            LOG.debug(
                "Door position read returned None; using cached state",
                extra={"cached_open": self._reading.open},
            )

            return self._reading.open

        door_limit = self._params.motors.by_name(MotorName.DOOR).lim
        position_mm = self._normalize_position(position_mm)

        if self._is_position_out_of_range(position_mm, door_limit) is not False:
            # Garbage counter readings are a failed read to the held-door watch, never a position.
            position_mm = await self._handle_bad_reading(position_mm, door_limit, now)
            self._observe_held(position_mm)
            if position_mm is None:
                return self._reading.open
        else:
            self._observe_held(position_mm)

        self._reading.bad_reading_count = 0
        threshold = self._tuning.open_threshold_mm
        inferred = position_mm > threshold

        if inferred == self._reading.open:
            self._reading.clear_candidate()
            self._reading.last_read_at = now

            return self._reading.open

        if self._tuning.debounce_s <= 0:
            self._reading.open = inferred
            self._reading.last_read_at = now
            LOG.debug(
                "Door state inferred",
                extra={
                    "position_mm": position_mm,
                    "open": inferred,
                    "threshold_mm": threshold,
                },
            )

            return self._reading.open

        if self._reading.candidate_state != inferred:
            self._reading.candidate_state = inferred
            self._reading.candidate_since = now
            return self._reading.open

        assert self._reading.candidate_since is not None

        if now - self._reading.candidate_since >= self._tuning.debounce_s:
            self._reading.open = inferred
            self._reading.last_read_at = now
            self._reading.clear_candidate()
            LOG.debug(
                "Door state inferred",
                extra={
                    "position_mm": position_mm,
                    "open": inferred,
                    "threshold_mm": threshold,
                    "debounce_s": self._tuning.debounce_s,
                },
            )

        return self._reading.open

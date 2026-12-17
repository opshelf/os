from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from hardware.controller import (
    SharedModbusController,
    bounded_transactions,
    port_priority,
)
from hardware.motors import motion_log, motion_start, motor_helpers

if TYPE_CHECKING:
    from hardware.curtain import MotionSafetyInterlock
    from hardware.gpio.types import DigitalInput

from hardware.exceptions import (
    HardwareError,
    MotionGuardRefusedResume,
    MotorConfigError,
    MotorError,
    MotorLimitError,
    MotorSafetyStopError,
    MotorTimeoutError,
)

MOTOR_MOVE_TIMEOUT = 180.0
MOTOR_HOME_TIMEOUT = 180.0
MOTOR_JOG_TIMEOUT = 10.0
MOTOR_WAIT_TIMEOUT = 60.0
POSITION_TOLERANCE_MM = 1.0
NOOP_POSITION_TOLERANCE_MM = 0.01
# Drives settle a few hundredths short of a commanded target; a stale complete bit can only pass for
# done here if the whole move was shorter than this.
SETTLED_ON_TARGET_TOLERANCE_MM = 0.1
# A drive that completed its move holds the commanded pulse target; re-commanding that target
# sends zero pulses. Only an axis read this close to the target is taken to still hold it (lb4a-9
# x settles up to ~0.19 mm short when travelling +x).
HELD_PULSE_MAX_OFFSET_MM = 0.5
HOME_APPROACH_TOLERANCE_MM = 1.0
DEFAULT_HOME_APPROACH_BACKOFF_MM = 5.0
# Y following-error trip for homing only, where alarm 32 marks the hard stop; restored to
# max_following_error after (lb4a-9 lifts peak 1.2 mm, 2026-11-24).
HOME_FOLLOWING_ERROR_MM = 10.0
Y_HOME_SETTLE_LIFT_MM = 5.0
# lb4a-5 stalls Y on the next move after returning to 0 from the settle lift; 2 mm holds.
# Only homing takes Y below this.
Y_MIN_TARGET_MM = 2.0
ALARM_DETECT_FOLLOWING_ERROR_BIT = 2
# A raw drive value that is not the following error, then profile (command pulses) and feedback
# (encoder counts) position: three signed 32-bit values, high word first (CL57RS manual p.25).
# The trial uses profile and feedback. Read only while a trace is open, with one bounded
# attempt, and never again after a read fails.
FOLLOWING_ERROR_TRACE_REGISTER = 0x1010
FOLLOWING_ERROR_TRACE_READ_TIMEOUT_S = 0.1
# Control word 0x1122 resets the alarm history, an EEPROM write that leaves the drive
# deaf for ~0.5 s (the next frame is answered late or dropped). Homing keeps it;
# per-move alarm clears do not.
ALARM_HISTORY_RESET = 0x1122
# Slow replies to the frame after it landed ~0.49 s later; nothing is sent to the drive
# before this, since a frame it drops holds the shared port for the 2 s Modbus timeout.
ALARM_HISTORY_RESET_BUSY_S = 0.6
# Diagnostic reads for the power-loss/belt investigation. Addresses from the CL2B-RS808AC
# manual (5.8 status monitoring, 5.10 alarms) and the CL2B series table (Pr4.27, Pr6.15/16);
# the RS507 is unconfirmed for some, so each group gets one bounded attempt per read. Following
# error and bus voltage are dropped for the process after WINDOW_DIAGNOSTIC_MAX_FAILURES failures
# in a row, the firmware and other one-shot groups after their first failure. Profile/feedback
# position scale as in y_descent_trial.peak_following_error.
DIAGNOSTIC_MOTORS = frozenset({"y_axis"})
DIAGNOSTIC_READ_TIMEOUT_S = 0.1
PROFILE_FEEDBACK_POSITION_REGISTER = 0x1012
BUS_VOLTAGE_REGISTER = 0x0177
# Each diagnostic read adds ~10 ms to the y poll (lb4a-9: 3 reads took it from ~48 to ~76 ms),
# so speed is left to the position samples and bus voltage is read every other pass.
BUS_VOLTAGE_EVERY_N_PASSES = 2
# z and stage read only the following error, and only in the cell window: z beyond
# Z_WINDOW_MIN_MM (the pick extension is ~172 mm), the stage for its whole move (~0.5 s).
# Their group is dropped after this many failures in a row, so one lost frame on the shared
# bus does not end it.
WINDOW_DIAGNOSTIC_MOTORS = frozenset({"z_axis", "stage"})
FEEDBACK_RESOLUTIONS_CPR = (4000, 8192, 10000, 16384, 32768, 65536, 131072)
FEEDBACK_LEARN_MIN_REV = 0.25
FEEDBACK_LEARN_TOLERANCE = 0.05
Z_WINDOW_MIN_MM = 120.0
WINDOW_DIAGNOSTIC_MAX_FAILURES = 3
# A torn read takes profile and feedback a revolution apart. No real following error lies beyond
# the drive's own trip (Pr0.05: max_following_error encoder counts) plus this margin; inside it a
# read beyond half a revolution is torn only when it sits about a revolution off the previous
# accepted read of the move (0 at its start, and for an axis at rest).
TORN_READ_TRIP_MARGIN = 1.02
TORN_READ_REV_TOLERANCE = 0.25
FIRMWARE_INFO_REGISTERS = (0x01FF, 0x0201)
MOTOR_STOP_REASON_REGISTER = 0x2201
ALARM_HISTORY_REGISTER = 0x2221
# 15 in the RS808AC map; the series manual says the drive keeps 10.
ALARM_HISTORY_COUNTS = (15, 10)
# Y zeroes only once the homing trip is cleared and 0x6002 reads ready (0x000P):
# a 0x21 written while it still reads 0x0040 (quick stop) is silently dropped.
TRIGGER_READY_MASK = 0xFFF0
ZERO_TOLERANCE_MM = 0.25
ZERO_SETTLE_TIMEOUT_S = 1.0
ZERO_SETTLE_POLL_S = 0.02
MOTION_STATUS_FAULT_BIT = 0
MOTION_STATUS_RUNNING_BIT = 2
HOME_LIMIT_VERIFY_TIMEOUT_S = 0.5
# A healthy seek reaches its hard stop well under a second after the home switch engages
# (lb5-2: whole tool-axis seeks take 0.5-1.0 s). Still driving after this means the drive
# turns while the axis stays put on its switch (a slipping coupling or belt), and without a
# limit the seek would grind on until the no-progress timeout.
HOME_LIMIT_OVERRUN_S = 3.0
# A seek starts at most one full travel from its stop, so turning further means the drive runs
# the wrong way or turns without moving the axis (lb5-1 stage 2026-11-09: +54 mm/s away from home
# until the 30 s no-progress fault). Measured on the raw counter, which keeps counting while
# get_position() rejects readings past twice the travel.
HOME_OVERTRAVEL_MARGIN_MM = 20.0
HOME_OVERTRAVEL_MARGIN_FRACTION = 0.1
HOME_LIMIT_VERIFY_POLL_INTERVAL_S = 0.02
# SO2 as the drive's own brake output. 0x24 is BRAKE with no inversion: the
# output is open-collector common-anode, so asserted sinks the line, energises
# the relay and releases the brake. 0xA4 inverts that. 0xA1 (inverted
# path-complete) is deliberately absent -- it is a status signal, untied to the
# enable state, and it leaves Pr4.19/4.20/4.21 inert.
BRAKE_OUTPUT_FUNCTIONS = frozenset({0x24, 0xA4})
DEFAULT_BRAKE_RELEASE_DELAY_MS = 250
DEFAULT_BRAKE_ENGAGEMENT_DELAY_MS = 250
DEFAULT_BRAKE_ENGAGEMENT_SPEED_THRESHOLD = 10
DEFAULT_STALL_TIMEOUT_S = 5.0
SOFTWARE_STALL_CONFIRM_DELAY_S = 0.05

# Axes that give up their enable between moves so the load rests on the brake
# rather than on holding current. Only Y hangs its load off the motor.
PARKED_AXES = frozenset({"y_axis"})

# Pr4.02 on a parked axis: DI1 inert, N.C. polarity retained. With no input
# carrying the ENABLE function, Pr0.07 becomes the sole enable source, which is
# what makes a software disable mean anything -- Pr0.07 is a *forced* enable and
# at 0 it falls back to whichever input holds ENABLE.
ENABLE_INPUT_INERT = 0x0080
SOFTWARE_ENABLE_ON = 1
SOFTWARE_ENABLE_OFF = 0
MOTION_STATUS_ENABLE_BIT = 1
# The drive keeps current for Pr4.20 while the brake sets, so disable waits that
# long plus this margin before calling the drive stuck enabled.
DISABLE_CONFIRM_MARGIN_S = 0.25
DISABLE_POLL_S = 0.02
# Relay and armature lag on top of Pr4.19, and how long Pr0.07=1 may take to
# show as enabled before motion is refused.
BRAKE_RELEASE_MARGIN_S = 0.1
ENABLE_CONFIRM_TIMEOUT_S = 0.5
EEPROM_SAVE_COMMAND = 0x2211
EEPROM_SAVE_OK = 0x5555
EEPROM_SAVE_FAILED = 0xAAAA
EEPROM_SAVE_POLL_ATTEMPTS = 10
EEPROM_SAVE_POLL_DELAY_S = 0.05

Y_AXIS_RUNTIME_PROFILE = {
    "Ip": 60,
    "control_mode": 2,
    "ppr": 10000,
    "encoder_resolution_cpr": 4000,
    "brake_output_function": 0x24,
    "brake_release_delay_ms": 250,
    "brake_engagement_delay_ms": 250,
    "brake_engagement_speed_threshold": 10,
}

logger = logging.getLogger(__name__)


def _is_guard_refusal(exc: BaseException) -> bool:
    return getattr(exc, "motion_guard_refusal", False) is True


class MotorStatus(Enum):
    IDLE = 0
    MOVING = 1
    STOPPED = 2
    ERROR = 3
    FAULT = 4
    TIMEOUT = 5


TERMINAL_MOTOR_STATUSES = frozenset(
    {
        MotorStatus.ERROR,
        MotorStatus.FAULT,
        MotorStatus.TIMEOUT,
    }
)


@dataclass
class MotionWaitState:
    start_time: float
    last_movement_time: float
    last_pos: float | None = None
    has_moved: bool = False
    home_limit_engaged_at: float | None = None
    home_start_raw: int | None = None
    home_trip_hold_armed: bool = False
    # Wait-loop passes, for the loop period an invariant monitor's bus reads may stretch.
    iterations: int = 0
    # Consecutive supervision reads that failed (or, in shadow, ran past the bound).
    bus_misses: int = 0
    bus_reported: bool = False

    def reset(self, now: float) -> None:
        self.start_time = now
        self.last_movement_time = now
        self.last_pos = None
        self.has_moved = False
        self.home_limit_engaged_at = None
        self.home_start_raw = None
        self.home_trip_hold_armed = False


@dataclass(frozen=True)
class MotionSnapshot:
    status_word: int
    is_complete: bool
    has_fault_bit: bool


@dataclass(frozen=True)
class MotionAlarmState:
    alarm_code: int | None
    is_active: bool


@dataclass(frozen=True)
class MotionFaultState:
    is_fault: bool
    stall_detected: bool
    no_progress: bool


@dataclass
class MotionRecordEntry:
    timestamp: str
    elapsed_s: float
    motor_id: int
    motor_name: str | None
    status_word: int | None
    is_complete: bool | None
    has_fault_bit: bool | None
    alarm_code: int | None
    alarm_active: bool | None
    raw_position: int | None
    logical_position_mm: float | None
    position_read_latency_s: float | None
    position_delta_mm: float | None
    seconds_since_progress: float
    command_target_mm: float | None
    command_start_mm: float | None
    command_rpm: int | None
    command_accel: int | None
    safety_blocked: bool
    run_id: str | None
    correlation_id: str | None
    # Pr4.29 on axes with a drive-controlled brake: whether SO2 held the brake released.
    digital_output_state: int | None = None
    # DIAGNOSTIC_MOTORS only: commanded minus actual position and Pr4.27 bus voltage.
    following_error_mm: float | None = None
    bus_voltage_v: float | None = None


@dataclass(frozen=True)
class FollowingErrorSample:
    elapsed_s: float
    position_mm: float | None
    # 0x602C/D in command pulses.
    raw_position: int | None
    # Raw drive values. On the CL57RS 0x1010 is not the following error; profile (command
    # pulses) minus feedback (encoder counts), both zeroed per move, is.
    following_error: int
    profile_position: int
    feedback_position: int


@dataclass
class FollowingErrorTrace:
    samples: list[FollowingErrorSample] = field(default_factory=list)
    read_failed: bool = False


MOTION_FLIGHT_RECORDER_SIZE = 256
MOTION_FAULT_DUMP_DIR = Path("data/motion_faults")
MOTION_FAULT_DUMP_MAX_FILES = 256
MOTION_FAULT_DUMP_MAX_AGE_DAYS = 30.0


def _prune_motion_fault_dumps(
    directory: Path,
    *,
    max_files: int = MOTION_FAULT_DUMP_MAX_FILES,
    max_age_days: float = MOTION_FAULT_DUMP_MAX_AGE_DAYS,
    now: float | None = None,
) -> int:
    """Delete old flight recorder dumps so the dump directory stays bounded.

    Removes dumps older than max_age_days, then the oldest (by filename
    timestamp) beyond max_files. Returns the number of files deleted.
    """
    if not directory.is_dir():
        return 0
    timestamp = time.time() if now is None else now
    cutoff = timestamp - max_age_days * 86400.0
    entries = [
        entry
        for entry in directory.iterdir()
        if entry.is_file() and entry.suffix == ".json"
    ]
    if not entries:
        return 0

    def _mtime(entry: Path) -> float:
        try:
            return entry.stat().st_mtime
        except OSError:
            return 0.0

    doomed = {entry.name for entry in entries if _mtime(entry) < cutoff}
    survivors = sorted(
        (entry for entry in entries if entry.name not in doomed),
        key=lambda entry: entry.name,
    )
    if len(survivors) > max_files:
        for entry in survivors[: len(survivors) - max_files]:
            doomed.add(entry.name)

    deleted = 0
    for entry in entries:
        if entry.name not in doomed:
            continue
        try:
            entry.unlink()
            deleted += 1
        except OSError:
            continue
    return deleted


class Motor:
    _motor_id: int
    _controller: SharedModbusController
    _params: Any
    _cur_pos: int | None
    _stall_timeout: float
    _status: MotorStatus
    _last_bad_position_log_at: float | None

    def __init__(
        self,
        controller: SharedModbusController,
        params: Any,
        safety: MotionSafetyInterlock | None = None,
        home_limit_input: DigitalInput | None = None,
        home_trip_hold_s: float | None = None,
    ) -> None:
        """`home_trip_hold_s`: once a homing seek has moved onto its home switch, send this drive
        nothing for that long. The seek ends on alarm 32 at the hard stop, and the drive answers
        the first frame after that trip ~0.45 s late or not at all (then the shared port waits out
        the 2 s Modbus timeout). The hold must cover the switch-to-trip time plus that window;
        an axis whose trip comes later than the hold gains nothing and loses nothing."""
        self._motor_id = params.motor_id
        self._controller = controller
        self._params = params
        self._home_limit_input = home_limit_input
        self._home_trip_hold_s = home_trip_hold_s
        self._home_trip_hold_until: float | None = None
        self._motion_guard: Callable[[float | None], Awaitable[None]] | None = None
        # Sync check, consulted at move entry, every wait-loop iteration and before a safety
        # resume: returns the exception to stop with, or None. Skipped while homing.
        self._abort_check: Callable[[], BaseException | None] | None = None
        # Invariant checks this axis runs itself; see configure_invariants.
        self._report_invariant: Callable[[str, dict[str, Any]], None] | None = None
        self._position_jump_mm: float | None = None
        self._position_check_enforced = False
        self._bus_watch_mode = "off"
        self._bus_read_timeout_s = 0.2
        self._bus_max_missed_reads = 3
        # Set when the bus watch tripped on this axis: its drive stopped answering, so a stop to
        # it is bounded like a supervision read instead of retrying for the client's full budget.
        self._bus_silent = False
        self._cur_pos = None
        # Where the axis was last read at rest (arrival or zero confirmation), None once any motion
        # starts or the position is invalidated. Separate from _cur_pos: any get_position() rewrites
        # that, which would silently re-baseline an axis moved while idle.
        self._settled_pos: float | None = None
        self._stall_timeout = float(
            getattr(params, "stall_timeout_s", DEFAULT_STALL_TIMEOUT_S)
        )
        self._status = MotorStatus.IDLE
        self._pending_motion: Callable[[], Awaitable[None]] | None = None
        self._safety_interrupted_move = False
        self._target_pos: float | None = None
        self._last_fault_context: dict[str, Any] | None = None
        self._last_fault_was_hardware = False
        self._last_bad_position_log_at = None
        self._logger = logger.getChild(f"motor.{self._motor_id}")
        self._safety = safety
        self._simulated_fault = False
        self._home_guard_trip: str | None = None
        self._last_seen_raw_position: int | None = None
        self._on_move_complete: Callable[[float], None] | None = None
        self._on_init_progress: Callable[[str, str, str | None], None] | None = None
        # Set once the motor reports its own init failure; home() clears it, so a caller can tell a
        # guard refusal (raised before home() reports anything) from a failure already reported.
        self._init_failure_reported = False
        self._is_homed = False
        self._is_homing = False
        self._is_home_provisional = False
        self._hard_stopped = False
        self._should_skip_pre_home_once = False
        self._flight_recorder: deque[MotionRecordEntry] = deque(
            maxlen=MOTION_FLIGHT_RECORDER_SIZE
        )
        self._diagnostic_run_id: str | None = None
        self._diagnostic_correlation_id: str | None = None
        self._move_started_at: float | None = None
        # When the last move's trigger was written: its setup writes are done by then.
        self._move_triggered_at: float | None = None
        self._move_start_position: float | None = None
        self._move_target_position: float | None = None
        # Pulse target of the move in flight or last started, and the one the drive reported
        # reaching with nothing since (stop, disable, alarm clear, jog, home, zero) that could
        # move its command frame; None otherwise.
        self._move_pulse: int | None = None
        self._held_pulse: int | None = None
        self._move_rpm: int | None = None
        self._move_accel: int | None = None
        self._last_raw_position: int | None = None
        self._last_position_read_latency_s: float | None = None
        self._disabled_at: float | None = None
        self._hold_enabled = False
        self._following_error_trace: FollowingErrorTrace | None = None
        # robot.telemetry.enabled, read once: off, the drive sees only the reads main makes.
        self._telemetry = motion_log.ENABLED
        self._diagnostics_enabled = (
            self._telemetry and getattr(params, "motor_name", None) in DIAGNOSTIC_MOTORS
        )
        self._diagnostic_groups_failed: set[str] = set()
        self._window_diagnostics_enabled = (
            self._telemetry
            and getattr(params, "motor_name", None) in WINDOW_DIAGNOSTIC_MOTORS
        )
        self._diagnostic_failures: dict[str, int] = {}
        # Window and diagnostic following-error reads discarded as torn, this move.
        self._torn_following_error_reads = 0
        self._last_following_error = 0.0
        self._feedback_cpr: int | None = None
        # None until probed; 0 when the drive answers no history read.
        self._alarm_history_count: int | None = None
        self._diagnostic_passes = 0
        # Set when trial settings could not be restored; refuses the next trial.
        self._trial_restore_failed = False
        # Pr5.00 a trial holds; per-move descent switching leaves it alone while set.
        self._peak_current_override: int | None = None
        # Last Pr5.00 written and read back; None when unknown (failed write, not configured).
        self._written_peak_current: int | None = None
        configured_brake_output = getattr(self._params, "brake_output_function", None)
        self._configured_brake_output_function = (
            None if configured_brake_output is None else int(configured_brake_output)
        )
        self._brake_release_delay_ms = int(
            getattr(
                self._params,
                "brake_release_delay_ms",
                DEFAULT_BRAKE_RELEASE_DELAY_MS,
            )
        )
        self._brake_engagement_delay_ms = int(
            getattr(
                self._params,
                "brake_engagement_delay_ms",
                DEFAULT_BRAKE_ENGAGEMENT_DELAY_MS,
            )
        )
        self._brake_engagement_speed_threshold = int(
            getattr(
                self._params,
                "brake_engagement_speed_threshold",
                DEFAULT_BRAKE_ENGAGEMENT_SPEED_THRESHOLD,
            )
        )

    # ------------------------------------------------------------------ #
    #  Lifecycle
    # ------------------------------------------------------------------ #

    def _emit_init(
        self,
        phase: str,
        detail: str = "",
        reason: str | None = None,
        code: str | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        if phase == "failed":
            self._init_failure_reported = True
        reporter = getattr(self, "_on_init_progress", None)
        if reporter is None:
            return
        try:
            reporter(phase, detail, reason, code, params)
        except Exception:
            pass

    async def configure(self):
        self._held_pulse = None
        try:
            self._emit_init("configuring")
            self._logger.info(
                "Configuring motor",
                extra={"motor_id": self._motor_id, "limit_mm": self._params.lim},
            )

            # Clear any existing alarms
            await self.set_param("Control word", 0x1111)
            await self._reset_alarm_history("configure")
            await self._probe_drive_diagnostics()

            # Disable auto-homing to prevent blocking motion commands
            await self._controller.write_single_register(self._motor_id, 0x6000, 0x0000)

            # Configure motor parameters
            if getattr(self._params, "motor_name", None) == "y_axis":
                await self._configure_motor_electrical_parameters()
            else:
                # Preserve the existing configuration behavior for motors whose
                # model-specific encoder and electronic-gearing data was not part
                # of the Y-axis incident review.
                await self.set_param("Peak current", self._params.Ip)
                self._written_peak_current = int(self._params.Ip)

            if self._configured_brake_output_function is not None:
                await self._configure_brake_control()
            max_following_error = getattr(self._params, "max_following_error", 4000)
            await self.set_param(
                "Allowed max position following error", max_following_error
            )
            await self.set_param("Position loop Kp", 50)
            await self.set_param("Max stop time", 100)
            await self.set_param("Acceleration", self._params.accel)
            await self.set_param("Deceleration", self._params.accel)

            # Configure movement parameters
            await self.move_config()
            # Ip and the following-error limit were just written again.
            self._trial_restore_failed = False
        except Exception as e:
            self._emit_init("failed", detail="configure", code="motor_config_failed")
            self._logger.exception(
                "Failed to configure motor",
                extra={"motor_id": self._motor_id, "error": str(e)},
            )
            raise MotorConfigError(
                f"Failed to configure motor {self._motor_id}: {e!s}"
            ) from e

    def cleanup(self) -> None:
        return None

    async def idle(self) -> None:
        try:
            await self.stop()
        except Exception as e:
            self._logger.warning("Failed to idle motor: %s", e, exc_info=e)

    async def ready(self) -> None:
        try:
            await self.clear_alarm()
        except Exception as e:
            self._logger.warning("Failed to ready motor: %s", e, exc_info=e)

    # ------------------------------------------------------------------ #
    #  Low-level register I/O
    # ------------------------------------------------------------------ #

    async def set_param(self, register: str, value: int) -> None:
        try:
            reg_addr = motor_helpers.get_register_by_name(register)

            if reg_addr is None:
                raise ValueError(f"Invalid register name: {register}")

            await self._controller.write_single_register(
                self._motor_id, reg_addr, value
            )

        except Exception as e:
            if not isinstance(e, (MotorError, ValueError)):
                raise MotorError(f"Failed to set parameter {register}: {e!s}") from e
            raise

    async def get_param(self, register: str) -> int:
        try:
            reg_addr = motor_helpers.get_register_by_name(register)

            if reg_addr is None:
                raise ValueError(f"Invalid register name: {register}")

            val = await self._controller.read_holding_registers(
                self._motor_id, reg_addr
            )

            if val is not None:
                return int(val)

            raise MotorError(f"Failed to read register {register}")

        except Exception as e:
            if not isinstance(e, (MotorError, ValueError)):
                raise MotorError(f"Failed to get parameter {register}: {e!s}") from e
            raise

    # ------------------------------------------------------------------ #
    #  State accessors
    # ------------------------------------------------------------------ #

    @property
    def motor_name(self) -> str | None:
        return getattr(self._params, "motor_name", None)

    def is_homed(self) -> bool:
        return self._is_homed

    def is_homing(self) -> bool:
        return self._is_homing

    def invalidate_position(self) -> None:
        """Drop the axis coordinates; it must home before it moves on them again."""
        self._is_homed = False
        self._hard_stopped = True
        self._cur_pos = None
        self._settled_pos = None
        self._held_pulse = None

    def set_motion_guard(
        self, guard: Callable[[float | None], Awaitable[None]] | None
    ) -> None:
        """Run `guard(target_mm)` before every move, `guard(None)` before a home; it raises to refuse."""
        self._motion_guard = guard

    def set_abort_check(self, check: Callable[[], BaseException | None] | None) -> None:
        """Install the invariant check: `check()` returns None, or the exception this axis stops
        with. The drive is stopped with its position kept, and the exception propagates unwrapped."""
        self._abort_check = check

    def configure_invariants(
        self,
        report: Callable[[str, dict[str, Any]], None],
        *,
        position_jump_mm: float | None = None,
        position_check_enforced: bool = False,
        bus_watch_mode: str = "off",
        bus_read_timeout_s: float = 0.2,
        bus_max_missed_reads: int = 3,
    ) -> None:
        """`report(kind, details)` hears a broken invariant; it decides whether to trip (through the
        abort check) or only log. position_jump_mm None skips the position check; enforced, a move
        whose position cannot be read is refused rather than started on the cache. bus_watch_mode
        shadow counts slow supervision reads; enforce bounds them and counts failed ones."""
        self._report_invariant = report
        self._position_jump_mm = position_jump_mm
        self._position_check_enforced = position_check_enforced
        self._bus_watch_mode = bus_watch_mode
        self._bus_read_timeout_s = bus_read_timeout_s
        self._bus_max_missed_reads = bus_max_missed_reads

    def _report(self, kind: str, details: dict[str, Any]) -> None:
        if self._report_invariant is not None:
            self._report_invariant(kind, {"motor_id": self._motor_id, **details})

    async def _check_position_continuity(self) -> None:
        """Before a move, read where the axis actually is: one pushed, slipped off its brake or
        zeroed by a drive power cycle while idle no longer matches its cached position. The read
        is strict, so a garbage reading cannot pass by falling back to the cache."""
        cached = self._settled_pos
        if (
            self._position_jump_mm is None
            or self._is_homed is False
            or self._is_homing is True
            or cached is None
        ):
            # No at-rest reference: stopped mid-move (safety pause, trip, cancel) or jogged, where the
            # drive kept decelerating after the last read, so a difference is not evidence of a push.
            return
        try:
            actual = await self.get_position(strict=True)
        except MotorError as exc:
            if self._position_check_enforced is True:
                raise
            self._logger.warning(
                "Position continuity read failed; moving on the cached position",
                extra={"motor_id": self._motor_id, "cached_mm": cached},
                exc_info=exc,
            )
            return
        jump = abs(actual - cached)
        # INFO: shows an axis that was pushed or zeroed by a drive power cycle while idle, below
        # the trip threshold too; guard_checks sizes position_jump_mm from these lines.
        self._logger.info(
            "Position continuity",
            extra={
                "motor_id": self._motor_id,
                "cached_mm": cached,
                "actual_mm": actual,
            },
        )
        if jump > self._position_jump_mm:
            self._report(
                "axis_moved_unexpectedly",
                {
                    "cached_mm": round(cached, 3),
                    "actual_mm": round(actual, 3),
                    "jump_mm": round(jump, 3),
                },
            )
            self._raise_if_aborted()

    def _supervision_reads(self):
        """Bound the wait loop's reads while the bus watch enforces."""
        if self._bus_watch_mode == "enforce":
            return bounded_transactions(self._bus_read_timeout_s)
        return contextlib.nullcontext()

    def _note_supervision_miss(
        self, state: MotionWaitState, error: BaseException | None
    ) -> None:
        """Count one missed supervision pass (a failed or, in shadow, slow read) outside the drive's
        deaf window; report the first time the misses reach the limit in this wait."""
        if self.is_bus_busy() is True:
            return
        state.bus_misses += 1
        if (
            state.bus_misses >= self._bus_max_missed_reads
            and state.bus_reported is False
        ):
            state.bus_reported = True
            self._trip_bus_unresponsive(state, error)

    def _is_move_timed_out(self, state: MotionWaitState, timeout: float) -> bool:
        return time.monotonic() - state.start_time > timeout

    def _abort_error(self) -> BaseException | None:
        # A home is the reset that clears a trip, not a carry.
        if self._abort_check is None or self._is_homing is True:
            return None
        error = self._abort_check()
        if error is not None:
            error.motion_guard_refusal = True
        return error

    def _raise_if_aborted(self) -> None:
        error = self._abort_error()
        if error is not None:
            raise error

    def read_home_limit(self) -> bool | None:
        """Engaged state of the home limit switch, or None when the motor has none."""
        if self._home_limit_input is None:
            return None
        return self._home_limit_input.read()

    def is_hard_stopped(self) -> bool:
        return self._hard_stopped

    def is_bus_busy(self) -> bool:
        """Report whether frames to this drive are held back (e.g. after the alarm-history
        reset), without touching the bus. A read now would sleep out the window."""
        return self._controller.is_unit_busy(self._motor_id)

    def position_mm(self) -> float | None:
        """Last position tracked in-process, without touching the bus."""
        return self._cur_pos

    def set_diagnostic_context(
        self,
        *,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        self._diagnostic_run_id = run_id
        self._diagnostic_correlation_id = correlation_id

    def _record_flight_snapshot(
        self,
        snapshot: MotionSnapshot | None,
        alarm_state: MotionAlarmState | None,
        state: MotionWaitState,
        position_delta: float | None,
        digital_output_state: int | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        now = time.monotonic()

        entry = MotionRecordEntry(
            timestamp=datetime.now(UTC).isoformat(),
            elapsed_s=now - state.start_time,
            motor_id=self._motor_id,
            motor_name=getattr(self._params, "motor_name", None),
            status_word=None if snapshot is None else snapshot.status_word,
            is_complete=None if snapshot is None else snapshot.is_complete,
            has_fault_bit=None if snapshot is None else snapshot.has_fault_bit,
            alarm_code=None if alarm_state is None else alarm_state.alarm_code,
            alarm_active=None if alarm_state is None else alarm_state.is_active,
            raw_position=self._last_raw_position,
            logical_position_mm=self._cur_pos,
            position_read_latency_s=self._last_position_read_latency_s,
            position_delta_mm=position_delta,
            seconds_since_progress=now - state.last_movement_time,
            command_target_mm=self._move_target_position,
            command_start_mm=self._move_start_position,
            command_rpm=self._move_rpm,
            command_accel=self._move_accel,
            safety_blocked=bool(self._safety and self._safety.blocked),
            run_id=self._diagnostic_run_id,
            correlation_id=self._diagnostic_correlation_id,
            digital_output_state=digital_output_state,
            **(diagnostics or {}),
        )
        self._flight_recorder.append(entry)
        if self._telemetry is False:
            return
        # Called on the way to stopping a failed move: telemetry must never raise past here.
        try:
            motion_log.MOTION_LOG.write(
                "sample",
                pi_undervoltage=motion_log.MOTION_LOG.pi_undervoltage(),
                **{
                    key: value
                    for key, value in asdict(entry).items()
                    if key != "timestamp"
                },
            )
        except Exception:
            self._logger.debug("Motion log write failed", exc_info=True)

    async def _read_brake_output_for_recorder(self) -> int | None:
        """Diagnostic only: a failed read must never fail the move it records."""
        if self._configured_brake_output_function is None:
            return None

        try:
            return await self.get_param("Digital output state")
        except Exception:
            return None

    async def _read_diagnostic_block(
        self, group: str, address: int, count: int, *, max_failures: int = 1
    ) -> tuple[int, ...] | None:
        """One bounded attempt; max_failures in a row drop the group for this process."""
        if group in self._diagnostic_groups_failed:
            return None
        try:
            block = tuple(
                await self._controller.read_holding_register_block(
                    self._motor_id,
                    address,
                    count=count,
                    attempts=1,
                    modbus_retries=0,
                    modbus_timeout_s=DIAGNOSTIC_READ_TIMEOUT_S,
                )
            )
            if len(block) != count:
                raise MotorError(f"expected {count} registers, got {len(block)}")
            self._diagnostic_failures.pop(group, None)
            return block
        except Exception as exc:
            failures = self._diagnostic_failures.get(group, 0) + 1
            self._diagnostic_failures[group] = failures
            extra = {
                "motor_id": self._motor_id,
                "group": group,
                "register": hex(address),
                "failures": failures,
                "error": str(exc),
            }
            if failures < max_failures:
                self._logger.debug("Drive diagnostic read failed", extra=extra)
                return None
            self._diagnostic_groups_failed.add(group)
            self._logger.warning(
                "Drive diagnostic read failed; not read again", extra=extra
            )
            return None

    def _decode_following_error(
        self, block: tuple[int, ...]
    ) -> tuple[float | None, float | None]:
        """Following error and encoder feedback in mm from a 0x1012 x4 block; (None, None) on a
        WINDOW_DIAGNOSTIC_MOTORS drive whose feedback resolution is not learned yet."""
        profile = self._decode_raw_position(block[0], block[1])
        feedback = self._decode_raw_position(block[2], block[3])
        cpr = self._learn_feedback_cpr(profile, feedback)
        if cpr is None:
            if self._diagnostics_enabled is False:
                return None, None
            cpr = int(getattr(self._params, "encoder_resolution_cpr", 4000))
        mpr = float(self._params.mpr)
        profile_mm = profile / int(getattr(self._params, "ppr", 10000)) * mpr
        feedback_mm = feedback / cpr * mpr
        return round(profile_mm - feedback_mm, 3), round(feedback_mm, 4)

    def _learn_feedback_cpr(self, profile: int, feedback: int) -> int | None:
        """Signed encoder counts per revolution in the 0x1014 feedback register. CL2B firmware
        224 counts the configured 4000, firmware 202 counts 65536 and x counts backwards
        (lb4a-9, 2026-12-13), so it is learned from the first block at least a quarter turn
        from zero and snapped to a known resolution. Never while homing: lb4a-6 y (firmware 224)
        reads -3902 per turn on its homing seek but +4000 on every commanded move after it, and a
        sign learned there doubled the following error of each later move (2026-12-13)."""
        if self._feedback_cpr is not None:
            return self._feedback_cpr
        if self._is_homing is True:
            return None
        ppr = int(getattr(self._params, "ppr", 10000))
        if abs(profile) < ppr * FEEDBACK_LEARN_MIN_REV or feedback == 0:
            return None
        counts_per_rev = feedback / profile * ppr
        for resolution in FEEDBACK_RESOLUTIONS_CPR:
            if (
                abs(abs(counts_per_rev) - resolution)
                <= resolution * FEEDBACK_LEARN_TOLERANCE
            ):
                self._feedback_cpr = resolution if counts_per_rev > 0 else -resolution
                self._logger.info(
                    "Drive feedback resolution learned",
                    extra={
                        "motor_id": self._motor_id,
                        "feedback_cpr": self._feedback_cpr,
                        "configured_cpr": getattr(
                            self._params, "encoder_resolution_cpr", None
                        ),
                    },
                )
                motion_log.MOTION_LOG.write(
                    "feedback_cpr",
                    motor_id=self._motor_id,
                    motor_name=getattr(self._params, "motor_name", None),
                    feedback_cpr=self._feedback_cpr,
                    counts_per_rev=round(counts_per_rev, 1),
                )
                return self._feedback_cpr
        return None

    def _in_diagnostic_window(self, homing: bool) -> bool:
        if (
            self._window_diagnostics_enabled is False
            or homing is True
            or self._status is not MotorStatus.MOVING
        ):
            return False
        if getattr(self._params, "motor_name", None) == "z_axis":
            return self._cur_pos is not None and self._cur_pos > Z_WINDOW_MIN_MM
        return True

    async def _read_window_following_error(self) -> float | None:
        block = await self._read_diagnostic_block(
            "window_following_error",
            PROFILE_FEEDBACK_POSITION_REGISTER,
            4,
            max_failures=WINDOW_DIAGNOSTIC_MAX_FAILURES,
        )
        return None if block is None else self._plausible_following_error(block)

    def _plausible_following_error(self, block: tuple[int, ...]) -> float | None:
        """Following error of a window or diagnostic read, None for a torn read (lb4a-9 z,
        -16.949 mm once in 38,585 samples). Not a read failure: the group's failure count is
        untouched. Homing reads pass as they are: a seek's feedback says nothing."""
        following_error = self._decode_following_error(block)[0]
        if following_error is None or self._is_homing is True:
            return following_error
        if self._is_torn_read(following_error, self._last_following_error):
            self._count_torn_read(following_error)
            return None
        self._last_following_error = following_error
        return following_error

    def _is_torn_read(self, following_error: float, previous: float) -> bool:
        mpr = float(self._params.mpr)
        trip_mm = (
            int(getattr(self._params, "max_following_error", 4000))
            / int(getattr(self._params, "encoder_resolution_cpr", 4000))
            * mpr
        )
        if abs(following_error) > trip_mm * TORN_READ_TRIP_MARGIN:
            return True
        return (
            abs(following_error) > mpr / 2
            and abs(abs(following_error - previous) - mpr)
            <= mpr * TORN_READ_REV_TOLERANCE
        )

    def _count_torn_read(self, following_error: float) -> None:
        self._torn_following_error_reads += 1
        self._logger.debug(
            "Torn following-error read discarded",
            extra={
                "motor_id": self._motor_id,
                "following_error_mm": following_error,
                "torn_reads": self._torn_following_error_reads,
            },
        )

    async def _read_drive_diagnostics(
        self, homing: bool = False
    ) -> dict[str, Any] | None:
        """Following error and bus voltage for DIAGNOSTIC_MOTORS, following error alone for
        WINDOW_DIAGNOSTIC_MOTORS inside their window; never fails a move."""
        if self._diagnostics_enabled is False and not self._in_diagnostic_window(
            homing
        ):
            return None
        try:
            if self._diagnostics_enabled is False:
                following_error = await self._read_window_following_error()
                if following_error is None:
                    return None
                return {"following_error_mm": following_error}
            return await self._read_drive_diagnostics_once()
        except Exception as exc:
            self._logger.warning(
                "Drive diagnostics failed",
                extra={"motor_id": self._motor_id, "error": str(exc)},
            )
            return None

    async def _read_drive_diagnostics_once(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        positions = await self._read_diagnostic_block(
            "following_error",
            PROFILE_FEEDBACK_POSITION_REGISTER,
            4,
            max_failures=WINDOW_DIAGNOSTIC_MAX_FAILURES,
        )
        if positions is not None:
            following_error = self._plausible_following_error(positions)
            if following_error is not None:
                values["following_error_mm"] = following_error
        self._diagnostic_passes += 1
        if self._diagnostic_passes % BUS_VOLTAGE_EVERY_N_PASSES != 1:
            return values
        voltage = await self._read_diagnostic_block(
            "bus_voltage",
            BUS_VOLTAGE_REGISTER,
            1,
            max_failures=WINDOW_DIAGNOSTIC_MAX_FAILURES,
        )
        if voltage is not None:
            if voltage[0] == 0:
                # The CS2RS sibling marks Pr4.27 invalid; a zero is that, not a dead bus.
                self._diagnostic_groups_failed.add("bus_voltage")
                self._logger.warning(
                    "Drive bus voltage reads 0; not read again",
                    extra={"motor_id": self._motor_id},
                )
            else:
                values["bus_voltage_v"] = voltage[0] / 10.0
        return values

    async def read_hold_snapshot(
        self, *, position: bool = True
    ) -> dict[str, float] | None:
        """Following error (fe), encoder feedback since the last move start (fb) and, with
        `position`, the actual position (pos), all mm, for an axis at rest. Bounded like the
        diagnostics, groups dropped after WINDOW_DIAGNOSTIC_MAX_FAILURES failures in a row;
        None at the first failed read, never raises, never touches the cached position."""
        if self._telemetry is False:
            return None
        try:
            if self.is_bus_busy() is True:
                return None
            block = await self._read_diagnostic_block(
                "hold_following_error",
                PROFILE_FEEDBACK_POSITION_REGISTER,
                4,
                max_failures=WINDOW_DIAGNOSTIC_MAX_FAILURES,
            )
            if block is None:
                return None
            fe, fb = self._decode_following_error(block)
            if fe is None or fb is None or self._is_torn_read(fe, 0.0):
                return None
            values: dict[str, float] = {"fe": fe, "fb": fb}
            if position is False:
                return values
            reg_high = getattr(self._params, "position_reg_high", 0x602C)
            reg_low = getattr(self._params, "position_reg_low", 0x602D)
            if abs(reg_low - reg_high) != 1:
                return None
            registers = await self._read_diagnostic_block(
                "hold_position",
                min(reg_high, reg_low),
                2,
                max_failures=WINDOW_DIAGNOSTIC_MAX_FAILURES,
            )
            if registers is None:
                return None
            pos_h, pos_l = registers if reg_high < reg_low else registers[::-1]
            logical = self._params.physical_to_logical(
                self._decode_raw_position(pos_h, pos_l)
                / getattr(self._params, "ppr", 10000)
                * self._params.mpr
            )
            if abs(logical) > self._params.lim * 2:
                return None
            values["pos"] = round(logical, 3)
            return values
        except Exception:
            self._logger.debug("Hold snapshot failed", exc_info=True)
            return None

    async def _read_alarm_history(self, context: str) -> None:
        """Log the drive's stored alarms before 0x1122 erases them. Diagnostic only."""
        if self._telemetry is False:
            return
        try:
            await self._read_alarm_history_once(context)
        except Exception as exc:
            self._alarm_history_count = 0
            self._logger.warning(
                "Drive alarm history read failed; not read again",
                extra={"motor_id": self._motor_id, "error": str(exc)},
            )

    async def _read_alarm_history_once(self, context: str) -> None:
        if self._alarm_history_count == 0:
            return
        counts = (
            ALARM_HISTORY_COUNTS
            if self._alarm_history_count is None
            else (self._alarm_history_count,)
        )
        history: tuple[int, ...] | None = None
        for count in counts:
            try:
                history = tuple(
                    await self._controller.read_holding_register_block(
                        self._motor_id,
                        ALARM_HISTORY_REGISTER,
                        count=count,
                        attempts=1,
                        modbus_retries=0,
                        modbus_timeout_s=DIAGNOSTIC_READ_TIMEOUT_S,
                    )
                )
                if len(history) != count:
                    raise MotorError(f"expected {count} registers, got {len(history)}")
                self._alarm_history_count = count
                break
            except Exception as exc:
                error = str(exc)
        if history is None:
            self._alarm_history_count = 0
            self._logger.warning(
                "Drive alarm history unreadable; not read again",
                extra={
                    "motor_id": self._motor_id,
                    "register": hex(ALARM_HISTORY_REGISTER),
                    "error": error,
                },
            )
            return
        stop_reason = await self._read_diagnostic_block(
            "stop_reason", MOTOR_STOP_REASON_REGISTER, 1
        )
        fields = {
            "motor_id": self._motor_id,
            "motor_name": getattr(self._params, "motor_name", None),
            "context": context,
            "alarm_history": [hex(code) for code in history],
            "stop_reason": None if stop_reason is None else hex(stop_reason[0]),
        }
        motion_log.MOTION_LOG.write("alarm_history", **fields)
        level = logging.WARNING if any(history) else logging.INFO
        self._logger.log(level, "Drive alarm history before reset", extra=fields)

    async def _probe_drive_diagnostics(self) -> None:
        """Startup record of firmware and, on DIAGNOSTIC_MOTORS, one diagnostic sample at rest."""
        if self._telemetry is False:
            return
        try:
            await self._probe_drive_diagnostics_once()
        except Exception as exc:
            self._logger.warning(
                "Drive diagnostics probe failed",
                extra={"motor_id": self._motor_id, "error": str(exc)},
            )

    async def _probe_drive_diagnostics_once(self) -> None:
        firmware = []
        for address in FIRMWARE_INFO_REGISTERS:
            block = await self._read_diagnostic_block(
                f"firmware_{address:04x}", address, 1
            )
            firmware.append(None if block is None else block[0])
        fields = {
            "motor_id": self._motor_id,
            "motor_name": getattr(self._params, "motor_name", None),
            "firmware_version": firmware[0],
            "firmware_info": firmware[1],
            **((await self._read_drive_diagnostics()) or {}),
        }
        motion_log.MOTION_LOG.write("probe", **fields)
        self._logger.info("Drive diagnostics probe", extra=fields)

    def _dump_flight_recorder(
        self,
        *,
        reason: str,
        state: MotionWaitState,
        snapshot: MotionSnapshot | None = None,
        alarm_state: MotionAlarmState | None = None,
        fault_state: MotionFaultState | None = None,
    ) -> str | None:
        if len(self._flight_recorder) == 0:
            return None

        try:
            MOTION_FAULT_DUMP_DIR.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            motor_name = (
                getattr(self._params, "motor_name", None) or f"motor_{self._motor_id}"
            )
            run_part = self._diagnostic_run_id or "no_run"
            filename = f"{now.strftime('%Y%m%dT%H%M%S.%fZ')}-{run_part}-{motor_name}-{reason}.json"
            path = MOTION_FAULT_DUMP_DIR / filename
            payload = {
                "created_at": now.isoformat(),
                "reason": reason,
                "motor_id": self._motor_id,
                "motor_name": motor_name,
                "run_id": self._diagnostic_run_id,
                "correlation_id": self._diagnostic_correlation_id,
                "target_position_mm": self._target_pos,
                "current_position_mm": self._cur_pos,
                "move_started_at_elapsed_s": None
                if self._move_started_at is None
                else time.monotonic() - self._move_started_at,
                "move_start_position_mm": self._move_start_position,
                "move_target_position_mm": self._move_target_position,
                "move_rpm": self._move_rpm,
                "move_accel": self._move_accel,
                "is_homed": self._is_homed,
                "hard_stopped": self._hard_stopped,
                "simulated_fault": self._simulated_fault,
                "stall_timeout_s": self._stall_timeout,
                "seconds_since_progress": time.monotonic() - state.last_movement_time,
                "status_word": None if snapshot is None else snapshot.status_word,
                "alarm_code": None if alarm_state is None else alarm_state.alarm_code,
                "alarm_active": None if alarm_state is None else alarm_state.is_active,
                "fault_state": None if fault_state is None else asdict(fault_state),
                "samples": [asdict(entry) for entry in self._flight_recorder],
            }
            path.write_text(
                json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8"
            )
            self._logger.warning(
                "Motion flight recorder dumped",
                extra={
                    "motor_id": self._motor_id,
                    "motor_name": motor_name,
                    "reason": reason,
                    "path": str(path),
                    "run_id": self._diagnostic_run_id,
                    "sample_count": len(self._flight_recorder),
                },
            )
            pruned = _prune_motion_fault_dumps(MOTION_FAULT_DUMP_DIR)
            if pruned > 0:
                self._logger.warning(
                    "Motion flight recorder dumps pruned",
                    extra={"motor_id": self._motor_id, "deleted_count": pruned},
                )
            return str(path)
        except Exception as exc:
            self._logger.warning(
                "Failed to dump motion flight recorder",
                extra={"motor_id": self._motor_id, "reason": reason, "error": str(exc)},
                exc_info=exc,
            )
            return None

    async def _read_bounded_position_registers(
        self,
        reg_high: int,
        reg_low: int,
        timeout_s: float,
    ) -> tuple[int, int]:
        # One transaction per block with no retries, so a dead drive fails inside timeout_s
        # instead of holding the shared port lock through the client's retry loop.
        async def read_block(address: int, count: int) -> tuple[int, ...]:
            return await self._controller.read_holding_register_block(
                self._motor_id,
                address,
                count=count,
                attempts=1,
                modbus_retries=0,
                modbus_timeout_s=timeout_s,
            )

        if abs(reg_low - reg_high) == 1:
            reg_start = min(reg_high, reg_low)
            first_reg, second_reg = await read_block(reg_start, 2)

            if reg_high == reg_start:
                return first_reg, second_reg

            return second_reg, first_reg

        (pos_l,) = await read_block(reg_low, 1)
        (pos_h,) = await read_block(reg_high, 1)

        return pos_h, pos_l

    @staticmethod
    def _decode_raw_position(pos_h: int, pos_l: int) -> int:
        pos = ((pos_h & 0xFFFF) << 16) | (pos_l & 0xFFFF)

        if pos & 0x8000_0000:
            pos -= 0x1_0000_0000

        return pos

    async def get_position(
        self, *, timeout_s: float | None = None, strict: bool = False
    ) -> float:
        """Read the encoder position in logical mm.

        `timeout_s` bounds the read for latency-critical callers: each transaction gets that
        Modbus timeout with no retries, and a garbage value raises rather than sleeping for a
        re-read or falling back to the cached position. `strict` raises instead of falling back
        when the re-read is still garbage, for safety checks that must not trust a stale value.
        """
        try:
            read_started_at = time.monotonic()
            reg_high = getattr(self._params, "position_reg_high", 0x602C)
            reg_low = getattr(self._params, "position_reg_low", 0x602D)

            if timeout_s is not None:
                pos_h, pos_l = await self._read_bounded_position_registers(
                    reg_high, reg_low, float(timeout_s)
                )
            elif abs(reg_low - reg_high) == 1:
                reg_start = min(reg_high, reg_low)
                (
                    first_reg,
                    second_reg,
                ) = await self._controller.read_holding_register_block(
                    self._motor_id,
                    reg_start,
                    count=2,
                )

                if reg_high == reg_start:
                    pos_h, pos_l = first_reg, second_reg
                else:
                    pos_l, pos_h = first_reg, second_reg
            else:
                pos_l = await self._controller.read_holding_registers(
                    self._motor_id, reg_low
                )
                pos_h = await self._controller.read_holding_registers(
                    self._motor_id, reg_high
                )

            if pos_l is None or pos_h is None:
                raise MotorError(
                    f"Failed to read position registers for motor {self._motor_id}"
                )

            pos = self._decode_raw_position(pos_h, pos_l)

            ppr = getattr(self._params, "ppr", 10000)
            physical_pos = (pos / ppr) * self._params.mpr
            logical_pos = self._params.physical_to_logical(physical_pos)

            max_valid = self._params.lim * 2

            if abs(logical_pos) > max_valid and timeout_s is not None:
                raise MotorError(
                    f"Garbage position {logical_pos:.2f} from motor {self._motor_id} on a bounded read"
                )

            if abs(logical_pos) > max_valid:
                self._logger.debug(
                    "Garbage position detected, retrying",
                    extra={
                        "motor_id": self._motor_id,
                        "raw_pos": pos,
                        "logical_pos": logical_pos,
                        "limit": self._params.lim,
                    },
                )

                await asyncio.sleep(0.1)

                if abs(reg_low - reg_high) == 1:
                    reg_start = min(reg_high, reg_low)
                    (
                        first_reg,
                        second_reg,
                    ) = await self._controller.read_holding_register_block(
                        self._motor_id,
                        reg_start,
                        count=2,
                    )

                    if reg_high == reg_start:
                        pos_h, pos_l = first_reg, second_reg
                    else:
                        pos_l, pos_h = first_reg, second_reg
                else:
                    pos_l = await self._controller.read_holding_registers(
                        self._motor_id, reg_low
                    )
                    pos_h = await self._controller.read_holding_registers(
                        self._motor_id, reg_high
                    )

                if pos_l is None or pos_h is None:
                    raise MotorError(
                        f"Failed to re-read position for motor {self._motor_id}"
                    )

                pos = self._decode_raw_position(pos_h, pos_l)

                physical_pos = (pos / ppr) * self._params.mpr
                logical_pos = self._params.physical_to_logical(physical_pos)

                if abs(logical_pos) > max_valid:
                    self._last_seen_raw_position = pos
                    if strict is True:
                        self._last_raw_position = None
                        raise MotorError(
                            f"Garbage position {logical_pos:.2f} from motor {self._motor_id} persists after retry"
                        )
                    fallback_pos = self._cur_pos if self._cur_pos is not None else 0.0

                    now = time.monotonic()

                    should_log = (
                        self._last_bad_position_log_at is None
                        or now - self._last_bad_position_log_at >= 60.0
                    )

                    if should_log:
                        self._last_bad_position_log_at = now

                        self._logger.warning(
                            "Garbage position persists after retry, using last known position",
                            extra={
                                "motor_id": self._motor_id,
                                "logical_pos": logical_pos,
                                "fallback_pos": fallback_pos,
                                "has_cached_position": self._cur_pos is not None,
                            },
                        )

                    self._last_raw_position = None
                    self._last_position_read_latency_s = (
                        time.monotonic() - read_started_at
                    )
                    return fallback_pos

            self._last_raw_position = pos
            self._last_seen_raw_position = pos
            self._last_position_read_latency_s = time.monotonic() - read_started_at
            self._cur_pos = logical_pos

            return logical_pos

        except Exception as e:
            if not isinstance(e, MotorError):
                raise MotorError(
                    f"Failed to get position for motor {self._motor_id}: {e!s}"
                ) from e
            raise

    # ------------------------------------------------------------------ #
    #  Brake management
    # ------------------------------------------------------------------ #

    def _expected_motor_electrical_settings(self) -> dict[str, int]:
        return {
            "Control Mode": int(getattr(self._params, "control_mode", 2)),
            "Pulse/revolution": int(getattr(self._params, "ppr", 10000)),
            "Encoder resolution": int(
                getattr(self._params, "encoder_resolution_cpr", 4000)
            ),
            # Y switches Pr5.00 per move direction, so a check between moves expects the last write.
            "Peak current": int(
                self._params.Ip
                if self._written_peak_current is None
                else self._written_peak_current
            ),
        }

    def _validate_y_axis_runtime_profile(self) -> None:
        if getattr(self._params, "motor_name", None) != "y_axis":
            return

        configured_profile = {
            "Ip": int(self._params.Ip),
            "control_mode": int(getattr(self._params, "control_mode", 2)),
            "ppr": int(getattr(self._params, "ppr", 10000)),
            "encoder_resolution_cpr": int(
                getattr(self._params, "encoder_resolution_cpr", 4000)
            ),
            "brake_output_function": self._configured_brake_output_function,
            "brake_release_delay_ms": self._brake_release_delay_ms,
            "brake_engagement_delay_ms": self._brake_engagement_delay_ms,
            "brake_engagement_speed_threshold": self._brake_engagement_speed_threshold,
        }
        mismatches = [
            f"{field}={configured_profile[field]} (expected {expected})"
            for field, expected in Y_AXIS_RUNTIME_PROFILE.items()
            if configured_profile[field] != expected
        ]
        if mismatches:
            raise MotorConfigError(
                "Y-axis runtime profile does not match the installed-machine profile: "
                + ", ".join(mismatches)
            )

    async def _configure_motor_electrical_parameters(self) -> None:
        self._validate_y_axis_runtime_profile()
        self._written_peak_current = None
        settings = self._expected_motor_electrical_settings()

        for parameter_name, value in settings.items():
            await self.set_param(parameter_name, value)

        await self._read_and_verify_motor_electrical_parameters()
        self._written_peak_current = int(self._params.Ip)

    async def _read_and_verify_motor_electrical_parameters(self) -> dict[str, int]:
        settings = self._expected_motor_electrical_settings()
        actual_settings: dict[str, int] = {}

        for parameter_name, expected_value in settings.items():
            actual_value = await self.get_param(parameter_name)
            actual_settings[parameter_name] = actual_value
            if actual_value != expected_value:
                raise MotorConfigError(
                    f"Motor {self._motor_id} {parameter_name} readback mismatch: "
                    f"configured={expected_value}, read={actual_value}"
                )

        return actual_settings

    def require_brake_output_configuration(self) -> int:
        brake_output_function = self._configured_brake_output_function

        if brake_output_function not in BRAKE_OUTPUT_FUNCTIONS:
            raise MotorConfigError(
                f"Motor {self._motor_id} has no verified brake output configuration; "
                "set brake_output_function to 0x24 or 0xA4"
            )

        return brake_output_function

    def _expected_brake_control_settings(self) -> dict[str, int]:
        return {
            "Brake release delay": self._brake_release_delay_ms,
            "Brake engagement delay": self._brake_engagement_delay_ms,
            "Brake engagement speed threshold": self._brake_engagement_speed_threshold,
        }

    def _expected_persistent_brake_config(self) -> dict[str, int]:
        """The registers the drive must hold in EEPROM for brake control to work.

        Nothing at runtime writes any of these, so once the drive agrees with
        this the boot audit is a pure read and the EEPROM is never touched
        again. Peak current and Pr0.07 are deliberately absent: both are moved
        at runtime, so auditing them would see a legitimate value and provoke a
        needless save.
        """
        settings = {
            **self._expected_brake_control_settings(),
            "SO2 output function": self.require_brake_output_configuration(),
        }

        if self._park_when_idle:
            settings["SI1 input function"] = ENABLE_INPUT_INERT

        return settings

    async def _read_and_verify_brake_control(self) -> dict[str, int]:
        configured_function = self.require_brake_output_configuration()
        expected_settings = {
            "SO2 output function": configured_function,
            **self._expected_brake_control_settings(),
        }
        actual_settings: dict[str, int] = {}

        for parameter_name, expected_value in expected_settings.items():
            actual_value = await self.get_param(parameter_name)
            actual_settings[parameter_name] = actual_value
            if actual_value != expected_value:
                raise MotorConfigError(
                    f"Motor {self._motor_id} {parameter_name} readback mismatch: "
                    f"configured={expected_value}, read={actual_value}"
                )

        return actual_settings

    async def _audit_persistent_brake_config(self) -> dict[str, int]:
        expected = self._expected_persistent_brake_config()
        mismatches: dict[str, int] = {}

        for parameter_name, expected_value in expected.items():
            actual_value = await self.get_param(parameter_name)
            if actual_value != expected_value:
                mismatches[parameter_name] = actual_value

        return mismatches

    async def _save_parameters_to_eeprom(self) -> None:
        await self.set_param("Control word", EEPROM_SAVE_COMMAND)

        for _ in range(EEPROM_SAVE_POLL_ATTEMPTS):
            status = await self.get_param("Save status word")

            if status == EEPROM_SAVE_OK:
                return
            if status == EEPROM_SAVE_FAILED:
                raise MotorConfigError(
                    f"Motor {self._motor_id} reported an EEPROM save failure (0xAAAA)"
                )

            await asyncio.sleep(EEPROM_SAVE_POLL_DELAY_S)

        raise MotorConfigError(
            f"Motor {self._motor_id} did not confirm the EEPROM save within "
            f"{EEPROM_SAVE_POLL_ATTEMPTS * EEPROM_SAVE_POLL_DELAY_S:.2f}s"
        )

    async def _repair_persistent_brake_config(self) -> None:
        """Write the persistent brake config, then commit it to EEPROM.

        The write order matters for a suspended load. Pr0.07 goes high first so
        the motor stays energised across the transition; the sequencing delays
        land before SO2 becomes a brake output, because assigning SO2 can change
        the physical brake state immediately; DI1 is made inert last, since from
        that point Pr0.07 is the only thing that can enable the drive. Pr0.07
        drops back to 0 before the save: the save commits every RAM parameter,
        and a stored Pr0.07=1 powers the drive up force-enabled with the brake
        released until the first park.
        """
        if self._park_when_idle:
            await self.set_param("Forced enable by software", SOFTWARE_ENABLE_ON)

        for parameter_name, value in self._expected_brake_control_settings().items():
            await self.set_param(parameter_name, value)

        await self.set_param(
            "SO2 output function",
            self.require_brake_output_configuration(),
        )

        if self._park_when_idle:
            await self.set_param("SI1 input function", ENABLE_INPUT_INERT)

        remaining = await self._audit_persistent_brake_config()
        if remaining:
            raise MotorConfigError(
                f"Motor {self._motor_id} rejected the brake configuration: "
                + ", ".join(f"{name} read={value}" for name, value in remaining.items())
            )

        if self._park_when_idle:
            # Deliberate park: the brake sets through Pr4.20 / Pr4.21.
            await self.set_param("Forced enable by software", SOFTWARE_ENABLE_OFF)
            self._disabled_at = time.monotonic()

        await self._save_parameters_to_eeprom()

    async def _configure_brake_control(self) -> None:
        """Audit the drive's persistent brake config; repair and save only if wrong.

        Steady state is a read of four or five registers and nothing else. The
        EEPROM is written only when the drive genuinely disagrees, which after
        commissioning means never.
        """
        mismatches = await self._audit_persistent_brake_config()

        if not mismatches:
            self._logger.info(
                "Persistent brake configuration matches; no write required",
                extra={
                    "motor_id": self._motor_id,
                    "motor_name": getattr(self._params, "motor_name", None),
                },
            )
            return

        expected = self._expected_persistent_brake_config()
        self._logger.warning(
            "Persistent brake configuration mismatch; repairing and saving to EEPROM",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
                "mismatches": {
                    name: {"expected": expected[name], "read": value}
                    for name, value in mismatches.items()
                },
            },
        )

        await self._repair_persistent_brake_config()

        self._logger.warning(
            "Persistent brake configuration repaired and saved to EEPROM",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
            },
        )

        if "SI1 input function" in mismatches:
            # Manual 4.3.2 note 2: an input function change only takes effect
            # after the drive restarts. Until then DI1 still carries ENABLE and
            # Pr0.07=0 falls back to it, so the axis will not park.
            self._logger.warning(
                "DI1 function changed; POWER-CYCLE THE DRIVE for it to take "
                "effect. Until then the software disable will not de-energise "
                "this axis and the load stays on motor current",
                extra={
                    "motor_id": self._motor_id,
                    "motor_name": getattr(self._params, "motor_name", None),
                    "previous_function": mismatches["SI1 input function"],
                    "configured_function": ENABLE_INPUT_INERT,
                },
            )

    async def _verify_brake_output_before_motion_trigger(self) -> None:
        if getattr(self._params, "motor_name", None) != "y_axis":
            return

        configured_function = self.require_brake_output_configuration()
        register_function = await self.get_param("SO2 output function")

        if register_function != configured_function:
            raise MotorConfigError(
                f"Motor {self._motor_id} SO2 readback mismatch: "
                f"configured=0x{configured_function:02X}, read=0x{register_function:02X}"
            )

    async def get_brake_output_diagnostics(self) -> dict[str, int]:
        configured_function = self.require_brake_output_configuration()
        motor_settings = await self._read_and_verify_motor_electrical_parameters()
        settings = await self._read_and_verify_brake_control()
        output_state = await self.get_param("Digital output state")
        software_enable = await self.get_param("Forced enable by software")
        enable_input_function = await self.get_param("SI1 input function")
        input_state = await self.get_param("Digital input state")
        drive_enabled = await self.is_drive_enabled()

        return {
            "enable_input_function": enable_input_function,
            "software_enable": software_enable,
            "digital_input_state": input_state,
            "drive_enabled": int(drive_enabled),
            "control_mode": motor_settings["Control Mode"],
            "command_pulses_per_revolution": motor_settings["Pulse/revolution"],
            "encoder_resolution_cpr": motor_settings["Encoder resolution"],
            "peak_current_setting": motor_settings["Peak current"],
            "configured_function": configured_function,
            "register_function": settings["SO2 output function"],
            "release_delay_ms": settings["Brake release delay"],
            "engagement_delay_ms": settings["Brake engagement delay"],
            "engagement_speed_threshold": settings["Brake engagement speed threshold"],
            "output_state": output_state,
        }

    # ------------------------------------------------------------------ #
    #  Enable / park
    # ------------------------------------------------------------------ #

    @property
    def _park_when_idle(self) -> bool:
        return getattr(self._params, "motor_name", None) in PARKED_AXES

    @property
    def _brake_release_s(self) -> float:
        return self._brake_release_delay_ms / 1000.0

    async def is_drive_enabled(self) -> bool:
        """Bit1 of the motion status word: what the drive thinks its enable is."""
        status = await self.get_param("Motion status")
        return bool(status & (1 << MOTION_STATUS_ENABLE_BIT))

    async def enable(self) -> None:
        """Energise, then give the drive its own Pr4.19 to release the brake.

        The wait is not the host sequencing the brake -- nothing here commands
        it. It is the host declining to command motion until the drive has had
        the time it was configured to need. Firing PR0 into a brake that is
        still set is the failure this axis already has a runbook for. A recent
        disable is first allowed to finish its Pr4.20 engagement, and the
        enable is read back before any dwell counts.
        """
        if self._disabled_at is not None:
            settle_s = (
                self._disabled_at
                + self._brake_engagement_delay_ms / 1000.0
                + DISABLE_CONFIRM_MARGIN_S
                - time.monotonic()
            )
            if settle_s > 0:
                await asyncio.sleep(settle_s)

        await self.set_param("Forced enable by software", SOFTWARE_ENABLE_ON)

        deadline = time.monotonic() + ENABLE_CONFIRM_TIMEOUT_S
        while await self.is_drive_enabled() is False:
            if time.monotonic() > deadline:
                raise MotorError(
                    f"Motor {self._motor_id} did not report enabled after Pr0.07=1"
                )
            await asyncio.sleep(DISABLE_POLL_S)

        await asyncio.sleep(self._brake_release_s + BRAKE_RELEASE_MARGIN_S)
        self._disabled_at = None

    async def disable(self) -> None:
        """De-energise. The drive holds current for Pr4.20 while the brake sets.

        Pr0.07 is a *forced* enable: at 0 the enable falls back to whichever
        digital input carries ENABLE. If any input still holds it -- or the
        drive declines to gate on IO at all -- the write lands and changes
        nothing, so the result is read back rather than assumed. This warns
        rather than raises: a drive that will not de-energise is still holding
        the load, which is not itself dangerous.
        """
        # A re-enabled drive takes up its command frame from where the axis stands.
        self._held_pulse = None
        await self.set_param("Forced enable by software", SOFTWARE_ENABLE_OFF)
        self._disabled_at = time.monotonic()

        deadline = (
            time.monotonic()
            + self._brake_engagement_delay_ms / 1000.0
            + DISABLE_CONFIRM_MARGIN_S
        )
        while await self.is_drive_enabled() is True:
            if time.monotonic() > deadline:
                break
            await asyncio.sleep(DISABLE_POLL_S)
        else:
            return

        self._logger.warning(
            "Drive still reports enabled after Pr0.07=0; the load is on motor "
            "current, not the brake",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
                "enable_input_function": await self.get_param("SI1 input function"),
                "digital_input_state": await self.get_param("Digital input state"),
                "digital_output_state": await self.get_param("Digital output state"),
            },
        )

    async def _enable_for_motion(self) -> None:
        if self._park_when_idle is False:
            return

        if self._hold_enabled is True and await self.is_drive_enabled() is True:
            return

        await self.enable()

    @asynccontextmanager
    async def hold_enabled(self):
        """Keep a parked axis energised across moves; park once on exit."""
        if self._park_when_idle is False or self._hold_enabled is True:
            yield
            return

        # Held moves keep the current they find, so the hold runs at Ip, written while parked.
        await self._apply_move_peak_current(None)
        self._hold_enabled = True
        try:
            await self.enable()
            yield
        finally:
            self._hold_enabled = False
            await self._park()

    async def _park(self) -> None:
        """Disable after motion, tolerating a bus that has already gone wrong.

        A failure to park is worth a warning and nothing more: the axis is left
        energised, which is the conservative state for a suspended load, and the
        caller's outcome is never masked. A hold defers the park to its exit.
        """
        if self._park_when_idle is False or self._hold_enabled is True:
            return

        try:
            await self.disable()
        except Exception as e:
            self._logger.warning(
                "Failed to park motor; left energised",
                extra={
                    "motor_id": self._motor_id,
                    "motor_name": getattr(self._params, "motor_name", None),
                    "error": str(e),
                },
                exc_info=e,
            )

    # ------------------------------------------------------------------ #
    #  Alarm / fault management
    # ------------------------------------------------------------------ #

    async def _reset_alarm_history(self, context: str) -> None:
        await self._read_alarm_history(context)
        await self._controller.write_single_register(
            self._motor_id,
            motor_helpers.get_register_by_name("Control word"),
            ALARM_HISTORY_RESET,
            busy_after_s=ALARM_HISTORY_RESET_BUSY_S,
        )

    async def clear_alarm(self) -> None:
        self._held_pulse = None
        try:
            await self.set_param("Control word", 0x1111)
            await self._controller.write_single_register(self._motor_id, 0x6000, 0x0000)
            await self.move_config()

            alarm_code: int | None = None

            for _ in range(3):
                alarm_code = await self.get_param("Current alarm")
                if alarm_code is None or alarm_code == 0:
                    break
                await asyncio.sleep(0.05)

            if alarm_code is not None and alarm_code != 0:
                raise MotorError(f"Alarm {alarm_code} persists after clear attempt")

            self._status = MotorStatus.STOPPED
            self._last_fault_context = None
        except Exception as e:
            if not isinstance(e, MotorError):
                raise MotorError(f"Failed to clear motor alarm: {e!s}") from e
            raise

    def ensure_not_faulted(self) -> None:
        """Refuse new moves while this axis is faulted, until clear_alarm() or home() resets it."""
        if (
            self._simulated_fault is False
            and self._status not in TERMINAL_MOTOR_STATUSES
        ):
            return

        fault_type = (
            "simulated fault" if self._simulated_fault else self._status.name.lower()
        )
        error = MotorError(
            f"Motor {self._motor_id} is in {fault_type} state; clear the alarm or home it before moving"
        )
        fault_context = (
            dict(self._last_fault_context)
            if isinstance(self._last_fault_context, dict)
            else {
                "motor_id": self._motor_id,
                "simulated": self._simulated_fault,
                "status": self._status.name,
            }
        )
        error.fault_context = fault_context
        raise error

    def set_fault(self) -> None:
        self._held_pulse = None
        self._simulated_fault = True
        self._status = MotorStatus.FAULT
        self._hard_stopped = True
        self._is_homed = False

        self._logger.warning(
            "Simulated fault triggered",
            extra={"motor_id": self._motor_id},
        )

    # ------------------------------------------------------------------ #
    #  Movement configuration
    # ------------------------------------------------------------------ #

    async def move_config(self) -> None:
        self._held_pulse = None
        try:
            await self.set_param("Control word", 0x1111)

            await self._controller.write_single_register(self._motor_id, 0x6000, 0x0000)

            await self.set_param("Motion of Path 0", 0x1)
            await self.set_param("Motor direction", self._params.dr)
            await self.set_param("Velocity", self._params.rpm)

        except Exception as e:
            raise MotorConfigError(
                f"Failed to configure movement parameters: {e!s}"
            ) from e

    def _is_physical_mapping_inverted(self) -> bool:
        p0 = self._params.phys_at_zero if self._params.phys_at_zero is not None else 0
        pm = (
            self._params.phys_at_max
            if self._params.phys_at_max is not None
            else self._params.lim
        )
        return p0 > pm

    async def _start_absolute_move(
        self,
        value: float,
        rpm: int | None = None,
        accel: int | None = None,
    ) -> bool:
        original_value = value
        value = self._clamp_target(value)

        await self._check_position_continuity()

        if value != original_value:
            self._logger.warning(
                "Target position clamped to motor limits",
                extra={
                    "motor_id": self._motor_id,
                    "requested_mm": original_value,
                    "clamped_mm": value,
                    "limit_mm": self._params.lim,
                },
            )

        if (
            self._cur_pos is not None
            and abs(value - self._cur_pos) <= NOOP_POSITION_TOLERANCE_MM
        ):
            self._logger.info(
                "Motor move skipped because target matches current position",
                extra={
                    "motor_id": self._motor_id,
                    "motor_name": getattr(self._params, "motor_name", None),
                    "position_mm": self._cur_pos,
                    "target_mm": value,
                    "tolerance_mm": NOOP_POSITION_TOLERANCE_MM,
                },
            )
            return False

        self._target_pos = value
        self._held_pulse = None
        physical_pos = self._params.logical_to_physical(value)
        pulse = self._pulse_words(value)

        # Every move writes its own profile: the registers otherwise keep whatever the
        # last move, home or move_config() left, and the logged rpm/accel would lie. That
        # includes the path mode and direction: a home or jog that failed part-way leaves
        # the homing or relative mode and the home direction, which would run this absolute
        # move as a homing seek, as a relative move, or reversed.
        move_rpm = int(rpm or self._params.rpm)
        move_accel = int(accel or self._params.accel)
        await self.set_param("Motion of Path 0", 0x1)
        await self.set_param("Motor direction", self._params.dr)
        await self.set_param("Velocity", move_rpm)
        await self.set_param("Acceleration", move_accel)
        await self.set_param("Deceleration", move_accel)

        await self.set_param("Position High", pulse[0])
        await self.set_param("Position Low", pulse[1])
        await self._apply_move_peak_current(
            None if self._cur_pos is None else value - self._cur_pos
        )

        self._logger.debug(
            "Set position registers",
            extra={
                "motor_id": self._motor_id,
                "target_logical_mm": value,
                "physical_mm": physical_pos,
                "pulse_high": pulse[0],
                "pulse_low": pulse[1],
                "total_pulses": (pulse[0] << 16) | pulse[1],
            },
        )

        await self._verify_brake_output_before_motion_trigger()
        await self._enable_for_motion()
        self._settled_pos = None
        try:
            async with motion_start.start_slot(
                self.motor_name, motion_start.ramp_time_s(move_rpm, move_accel)
            ):
                await self._controller.write_single_register(
                    self._motor_id, motor_helpers.TRIGGER, 0x10
                )
            self._move_triggered_at = time.monotonic()

            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            # The trigger may have landed; no wait_for_move is watching yet, so stop the drive.
            await asyncio.shield(self._stop_and_clear_motion())
            raise

        self._status = MotorStatus.MOVING
        self._pending_motion = functools.partial(
            self._start_absolute_move, value, rpm, accel
        )
        self._move_started_at = time.monotonic()
        self._move_start_position = self._cur_pos
        self._move_target_position = value
        self._move_pulse = (pulse[0] << 16) | pulse[1]
        self._move_rpm = move_rpm
        self._move_accel = move_accel
        self._flight_recorder.clear()
        self._torn_following_error_reads = 0
        self._last_following_error = 0.0

        self._logger.info(
            "Motor move started",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
                "start_position_mm": self._move_start_position,
                "target_mm": value,
                "distance_mm": None
                if self._move_start_position is None
                else value - self._move_start_position,
                "limit_mm": self._params.lim,
                "total_pulses": self._move_pulse,
                "rpm": self._move_rpm,
                "accel": self._move_accel,
                "peak_current": self._written_peak_current,
                "run_id": self._diagnostic_run_id,
                "correlation_id": self._diagnostic_correlation_id,
            },
        )

        return True

    def _clamp_target(self, value: float) -> float:
        lower_lim = getattr(self._params, "lower_lim", 0)
        if getattr(self._params, "motor_name", None) == "y_axis":
            lower_lim = max(lower_lim, Y_MIN_TARGET_MM)
        return min(max(value, lower_lim), self._params.lim)

    def _pulse_words(self, value: float) -> tuple[int, int]:
        """Position High/Low for an already clamped logical target."""
        return motor_helpers.rev_to_pulse(
            motor_helpers.mm_to_rev(
                self._params.logical_to_physical(value), self._params.mpr
            ),
            getattr(self._params, "ppr", 10000),
        )

    def holds_pulse_target(self, value: float) -> bool:
        """Whether a move to `value` would send the drive zero pulses: its last move to the same
        pulse target completed, nothing since moved its command frame, and the axis reads within
        HELD_PULSE_MAX_OFFSET_MM of the target."""
        if (
            self._held_pulse is None
            or self._is_homed is not True
            or self._hard_stopped is True
            or self._status is not MotorStatus.STOPPED
            or not isinstance(self._cur_pos, (int, float))
        ):
            return False
        value = self._clamp_target(value)
        if abs(self._cur_pos - value) > HELD_PULSE_MAX_OFFSET_MM:
            return False
        high, low = self._pulse_words(value)
        return (high << 16) | low == self._held_pulse

    # ------------------------------------------------------------------ #
    #  Public movement API
    # ------------------------------------------------------------------ #

    async def move_to_position(
        self,
        value: float,
        rpm: int | None = None,
        accel: int | None = None,
        *,
        homing: bool = False,
    ) -> None:
        self.ensure_not_faulted()
        self._raise_if_aborted()

        if self._motion_guard is not None:
            await self._motion_guard(value)

        await self._move_to_position(value, rpm, accel, homing=homing)

    async def _move_to_position(
        self,
        value: float,
        rpm: int | None = None,
        accel: int | None = None,
        *,
        homing: bool = False,
        recheck_guard: bool = True,
    ) -> None:
        try:
            self.ensure_not_faulted()

            if self._safety:
                waited = await self._wait_for_safety_clear(
                    "home_move" if homing else "move", target_mm=value
                )
                # A trip latched during the wait must refuse before any trigger is sent.
                self._raise_if_aborted()
                if waited is True and recheck_guard is True:
                    # Inside home() the guard ran as a home (no target), so recheck it the same way.
                    await self._recheck_motion_guard(None if self._is_homing else value)

            t0 = time.monotonic()
            self._last_fault_context = None
            self._last_fault_was_hardware = False
            did_start = await self._start_absolute_move(value, rpm, accel)
            if did_start is False:
                return
            status = await self.wait_for_move(timeout=MOTOR_MOVE_TIMEOUT, homing=homing)
            elapsed = time.monotonic() - t0

            if self._on_move_complete is not None:
                self._on_move_complete(elapsed)

            if status != MotorStatus.STOPPED:
                error_type = (
                    MotorTimeoutError if status == MotorStatus.TIMEOUT else MotorError
                )
                error = error_type(
                    f"Movement failed for motor {self._motor_id} (status={status.name})"
                )
                if self._last_fault_context is not None:
                    error.fault_context = self._last_fault_context
                raise error

            self._hard_stopped = False

        except Exception as e:
            if not isinstance(e, MotorError) and not _is_guard_refusal(e):
                error = MotorError(
                    f"Failed to move motor {self._motor_id} to position {value}mm: {e!s}"
                )
                fault_context = getattr(e, "fault_context", None)
                if isinstance(fault_context, dict):
                    error.fault_context = fault_context
                raise error from e
            raise

    async def move_to_position_no_wait(
        self,
        value: float,
        rpm: int | None = None,
        accel: int | None = None,
    ) -> bool:
        self.ensure_not_faulted()
        self._raise_if_aborted()

        if self._motion_guard is not None:
            await self._motion_guard(value)

        try:
            if self._safety:
                waited = await self._wait_for_safety_clear("move", target_mm=value)
                self._raise_if_aborted()
                if waited is True:
                    await self._recheck_motion_guard(value)

            return await self._start_absolute_move(value, rpm, accel)

        except Exception as e:
            if not isinstance(
                e, (MotorError, MotorLimitError)
            ) and not _is_guard_refusal(e):
                raise MotorError(f"Failed to start movement to {value}mm: {e!s}") from e
            raise

    async def jog(
        self, dist: float, rpm: int | None = None, homing: bool = False
    ) -> MotorStatus:
        self.ensure_not_faulted()
        self._raise_if_aborted()

        if self._motion_guard is not None:
            await self._motion_guard(None)

        return await self._jog(dist, rpm=rpm, homing=homing)

    async def _jog(
        self, dist: float, rpm: int | None = None, homing: bool = False
    ) -> MotorStatus:
        self._held_pulse = None
        self._move_pulse = None
        try:
            self.ensure_not_faulted()

            physical_dist = self._params.logical_to_physical_delta(dist)
            ppr = getattr(self._params, "ppr", 10000)
            pulse = motor_helpers.rev_to_pulse(
                motor_helpers.mm_to_rev(physical_dist, self._params.mpr), ppr
            )

            await self.set_param("Control word", 0x1111)
            await self.set_param("Motion of Path 0", 0x41)
            await self.set_param("Motor direction", self._params.dr)
            jog_rpm = rpm or self._params.rpm
            await self.set_param("Velocity", jog_rpm)
            await self.set_param("Acceleration", self._params.accel)
            await self.set_param("Deceleration", self._params.accel)
            await self.set_param("Position High", pulse[0])
            await self.set_param("Position Low", pulse[1])

            if self._safety:
                waited = await self._wait_for_safety_clear("jog")
                self._raise_if_aborted()
                if waited is True:
                    await self._recheck_motion_guard(None)

            self._safety_interrupted_move = False
            self._clear_pending_motion()
            await self._apply_move_peak_current(dist)
            await self._verify_brake_output_before_motion_trigger()
            await self._enable_for_motion()
            self._settled_pos = None
            async with motion_start.start_slot(
                self.motor_name, motion_start.ramp_time_s(jog_rpm, self._params.accel)
            ):
                await self._controller.write_single_register(
                    self._motor_id, motor_helpers.TRIGGER, 0x10
                )
            # Deliberately no _pending_motion here: a relative jog cannot be
            # restarted from the current position without travelling the full
            # distance again, so a safety pause stops the drive and jog() fails the
            # move instead of reporting the drive's path-complete bit for a move it
            # stopped halfway. The status still says MOVING while the jog runs.
            self._status = MotorStatus.MOVING

            t0 = time.monotonic()
            result = await self.wait_for_move(timeout=MOTOR_JOG_TIMEOUT, homing=homing)
            elapsed = time.monotonic() - t0

            if self._on_move_complete is not None:
                self._on_move_complete(elapsed)

            if result != MotorStatus.STOPPED:
                raise MotorError(f"Relative move failed (status={result.name})")

            if self._safety_interrupted_move is True:
                self._safety_interrupted_move = False

                raise MotorError(
                    "Relative move was stopped by the safety guard and did not complete"
                )

            await self.move_config()

            return MotorStatus.STOPPED

        except Exception as e:
            if not isinstance(
                e, (MotorError, MotorTimeoutError)
            ) and not _is_guard_refusal(e):
                raise MotorError(f"Relative move failed: {e!s}") from e
            raise

    async def stop(self) -> MotorStatus:
        self._held_pulse = None
        priority = port_priority.set(True)
        stop_started = time.monotonic()
        self._release_home_trip_hold()
        try:
            with (
                bounded_transactions(self._bus_read_timeout_s)
                if self._bus_silent
                else contextlib.nullcontext()
            ):
                await self._controller.write_single_register(
                    self._motor_id, motor_helpers.TRIGGER, 0x40
                )
            self._bus_silent = False
            self._log_stop_under_block(stop_started)
            if self._status in TERMINAL_MOTOR_STATUSES:
                return self._status

            self._status = MotorStatus.STOPPED
            return MotorStatus.STOPPED

        except Exception as e:
            raise MotorError(f"Failed to stop motor {self._motor_id}: {e!s}") from e
        finally:
            port_priority.reset(priority)

    def _log_stop_under_block(self, stop_started: float) -> None:
        """Interlock-block-to-stop-frame latency, for measuring an e-stop or remote stop. The wall
        time lines up with the server's "Remote stop received" line; the stop frame comes from the
        interlock pause or from the cancelled command, whichever reaches the port first."""
        blocked_for = getattr(self._safety, "blocked_for_s", None)
        blocked_for_s = blocked_for() if callable(blocked_for) else None
        if not isinstance(blocked_for_s, float):
            return
        self._logger.info(
            "Stop frame sent while the interlock is blocked",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
                "wall_time": time.time(),
                "since_block_ms": round(blocked_for_s * 1000, 1),
                "stop_write_ms": round((time.monotonic() - stop_started) * 1000, 1),
            },
        )

    # ------------------------------------------------------------------ #
    #  Wait / monitor
    # ------------------------------------------------------------------ #

    async def wait_for_move(
        self,
        timeout: float = MOTOR_WAIT_TIMEOUT,
        homing: bool = False,
        should_abort: Callable[[], bool] | None = None,
    ) -> MotorStatus:
        start_time = time.monotonic()
        state = MotionWaitState(
            start_time=start_time,
            last_movement_time=start_time,
        )

        self._logger.debug(
            "Waiting for motor motion",
            extra={"motor_id": self._motor_id, "timeout": timeout, "homing": homing},
        )

        did_cancel_motion = False
        snapshot: MotionSnapshot | None = None
        alarm_state: MotionAlarmState | None = None

        try:
            while True:
                if self._is_move_cancelled(should_abort) is True:
                    await self._cancel_motion(homing=homing)
                    did_cancel_motion = True
                    raise asyncio.CancelledError()

                abort = self._abort_error()
                if abort is not None:
                    await self._stop_for_invariant_trip()
                    did_cancel_motion = True
                    raise abort

                if state.home_trip_hold_armed is True and self.is_bus_busy() is True:
                    # A read now would only queue behind the hold; skipping it keeps cancel and
                    # abort checks live and keeps the wait out of the bus watch's slow passes.
                    # A safety block still stops the seek at once: its stop lifts the hold.
                    if await self._pause_for_safety_if_needed(state, homing=homing):
                        state.home_limit_engaged_at = None
                        continue
                    if self._is_move_timed_out(state, timeout):
                        return await self._finish_timeout(timeout, homing, state)
                    await asyncio.sleep(0.01)
                    continue

                state.iterations += 1
                # One miss per pass, however many of its reads failed; only a pass whose reads all
                # answered resets the count.
                pass_missed = False
                reads_started = time.monotonic()
                try:
                    with self._supervision_reads():
                        snapshot = await self._read_motion_snapshot()
                        position_delta = await self._update_motion_progress(state)
                except HardwareError as read_error:
                    if self._bus_watch_mode != "enforce":
                        raise
                    self._note_supervision_miss(state, read_error)
                    if self._is_move_timed_out(state, timeout):
                        return await self._finish_timeout(timeout, homing, state)
                    await asyncio.sleep(0.01)
                    continue
                if (
                    self._bus_watch_mode == "shadow"
                    and time.monotonic() - reads_started > self._bus_read_timeout_s
                ):
                    pass_missed = True
                    self._note_supervision_miss(state, None)

                if await self._pause_for_safety_if_needed(state, homing=homing):
                    state.home_limit_engaged_at = None
                    continue

                if snapshot.is_complete and self._is_completion_stable(state, homing):
                    return await self._finish_completed_move(homing, state)

                try:
                    with self._supervision_reads():
                        alarm_state = await self._read_alarm_state(homing, state)
                        brake_output = await self._read_brake_output_for_recorder()
                except HardwareError as read_error:
                    if self._bus_watch_mode != "enforce":
                        raise
                    self._note_supervision_miss(state, read_error)
                    if self._is_move_timed_out(state, timeout):
                        return await self._finish_timeout(timeout, homing, state)
                    await asyncio.sleep(0.01)
                    continue
                if pass_missed is False:
                    state.bus_misses = 0
                    self._bus_silent = False
                await self._read_following_error_for_trace(state)
                diagnostics = await self._read_drive_diagnostics(homing)
                self._record_flight_snapshot(
                    snapshot,
                    alarm_state,
                    state,
                    position_delta,
                    brake_output,
                    diagnostics,
                )

                if self._is_homing_limit_stop(homing, alarm_state, state):
                    return await self._finish_homing_limit_stop(
                        snapshot, alarm_state, state
                    )

                fault_state = self._detect_motion_fault(
                    snapshot, alarm_state, state, position_delta
                )

                if (
                    self._is_software_motion_fault_only(
                        snapshot, alarm_state, fault_state
                    )
                    is True
                    and await self._did_observe_progress_on_fresh_read(state) is True
                ):
                    continue

                if fault_state.is_fault:
                    return await self._finish_fault(
                        homing, snapshot, alarm_state, fault_state, state
                    )

                if homing is True:
                    trip = self._home_guard_trip_for(state)
                    if trip is not None:
                        return await self._finish_home_guard_trip(
                            trip, snapshot, alarm_state, state
                        )

                if self._is_move_timed_out(state, timeout):
                    return await self._finish_timeout(timeout, homing, state)

                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            if did_cancel_motion is False:
                await asyncio.shield(self._cancel_motion(homing=homing))
            raise
        except MotionGuardRefusedResume:
            # The drive is stopped where the pause left it and its encoder is still trusted.
            raise
        except Exception as exc:
            if _is_guard_refusal(exc):
                # An invariant trip stopped the drive on purpose; its encoder is still trusted.
                raise
            await self._fail_motion_monitoring(exc, homing, state, snapshot)
            raise

    async def _fail_motion_monitoring(
        self,
        exc: Exception,
        homing: bool,
        state: MotionWaitState,
        snapshot: MotionSnapshot | None,
    ) -> None:
        # The axis may still be moving. Record its last known position, then mark it unusable
        # before any await so a cancellation cannot leave it homed, and stop it before the
        # alarm read: after a bus timeout that read can hold the stop back by another full
        # timeout.
        self._record_flight_snapshot(snapshot, None, state, None)
        if self._status not in TERMINAL_MOTOR_STATUSES:
            self._status = MotorStatus.ERROR
        self.invalidate_position()
        if homing is True:
            # The seek may have stopped on the limit with the counter off; see _cancel_motion.
            self._should_skip_pre_home_once = True
        self._clear_pending_motion()

        stop_exc = await self._stop_to_completion()
        stop_error: str | None = None
        if stop_exc is not None:
            stop_error = str(stop_exc)
            self._logger.error(
                "Failed to stop motor after motion monitoring exception",
                extra={"motor_id": self._motor_id, "error": stop_error},
                exc_info=stop_exc,
            )

        # A pending cancellation request means the caller is being cancelled, whether it
        # arrived during the stop or was turned into this failure by a bus call.
        current = asyncio.current_task()
        cancelled = current is not None and current.cancelling() > 0
        alarm_state: MotionAlarmState | None = None
        alarm_read_error: str | None = None
        if cancelled is False:
            # Diagnostic only, so a cancellation during it still records the failure below.
            try:
                alarm_state = await self._read_alarm_state(homing, state)
            except asyncio.CancelledError:
                cancelled = True
            except Exception as alarm_exc:
                alarm_read_error = str(alarm_exc)

        dump_path = self._dump_flight_recorder(
            reason="motion_exception",
            state=state,
            snapshot=snapshot,
            alarm_state=alarm_state,
        )
        fault_context = {
            "motor_id": self._motor_id,
            "status_word": None if snapshot is None else snapshot.status_word,
            "alarm_code": None if alarm_state is None else alarm_state.alarm_code,
            "stall_detected": None,
            "no_progress": None,
            "safety_blocked": bool(self._safety and self._safety.blocked),
            "stop_error": stop_error,
            "flight_recorder_path": dump_path,
            "position_known": False,
        }
        if alarm_read_error is not None:
            fault_context["alarm_read_error"] = alarm_read_error
        exc.fault_context = fault_context

        if cancelled is True and stop_exc is None:
            # The axis is stopped, so the cancellation proceeds; it carries the failure's context
            # and is chained to it, so callers that report cancelled motion still see the fault.
            # A failed stop is not a clean cancel: the caller's re-raise surfaces it instead.
            cancellation = asyncio.CancelledError()
            cancellation.fault_context = fault_context
            raise cancellation from exc

    async def _stop_to_completion(self) -> BaseException | None:
        """Send the stop and wait for it even if the caller is cancelled meanwhile; return its
        failure, if any. A stop left running after the caller moved on could land on its next
        command to this motor and abort it.
        """
        task = asyncio.ensure_future(self.stop())
        while not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, Exception):
                pass
        if task.cancelled():
            return asyncio.CancelledError("the stop write was cancelled")
        return task.exception()

    def _home_guard_trip_for(self, state: MotionWaitState) -> str | None:
        if self._is_home_limit_overrun(state) is True:
            return "switch_overrun"
        if self._is_home_overtravel(state) is True:
            return "overtravel"
        return None

    def _is_home_limit_overrun(self, state: MotionWaitState) -> bool:
        if self._home_limit_input is None:
            return False
        try:
            engaged = self._home_limit_input.read()
        except Exception:
            return False

        now = time.monotonic()
        if engaged is not True:
            state.home_limit_engaged_at = None
            return False
        self._arm_home_trip_hold(state)
        if state.home_limit_engaged_at is None:
            state.home_limit_engaged_at = now
            return False
        return now - state.home_limit_engaged_at > HOME_LIMIT_OVERRUN_S

    def _arm_home_trip_hold(self, state: MotionWaitState) -> None:
        # Only once the seek has moved: a seek that starts on its switch needs a position change
        # read before the hold, or its trip would not count as the limit stop.
        if (
            self._home_trip_hold_s is None
            or state.home_trip_hold_armed is True
            or state.has_moved is False
        ):
            return
        state.home_trip_hold_armed = True
        self._home_trip_hold_until = time.monotonic() + self._home_trip_hold_s
        self._controller.hold_unit(self._motor_id, self._home_trip_hold_s)
        self._logger.debug(
            "Holding frames to the drive through its homing trip",
            extra={"motor_id": self._motor_id, "hold_s": self._home_trip_hold_s},
        )

    def _release_home_trip_hold(self) -> None:
        """A stop frame never waits out the trip hold: the hold is armed off one switch read, and
        a door still closing must stop now even if the frame lands in the drive's deaf window."""
        until, self._home_trip_hold_until = self._home_trip_hold_until, None
        if until is not None and until > time.monotonic():
            self._controller.release_unit(self._motor_id)

    def _home_overtravel_limit_mm(self) -> float:
        travel_mm = float(self._params.lim) - float(
            getattr(self._params, "lower_lim", 0.0) or 0.0
        )
        return travel_mm + max(
            HOME_OVERTRAVEL_MARGIN_MM, travel_mm * HOME_OVERTRAVEL_MARGIN_FRACTION
        )

    def _is_home_overtravel(self, state: MotionWaitState) -> bool:
        raw = self._last_seen_raw_position
        if raw is None:
            return False
        if state.home_start_raw is None:
            state.home_start_raw = raw
            return False
        ppr = getattr(self._params, "ppr", 10000)
        travelled_mm = abs(raw - state.home_start_raw) / ppr * float(self._params.mpr)
        return travelled_mm > self._home_overtravel_limit_mm()

    async def _finish_home_guard_trip(
        self,
        trip: str,
        snapshot: MotionSnapshot,
        alarm_state: MotionAlarmState,
        state: MotionWaitState,
    ) -> MotorStatus:
        await self.stop()
        self._clear_pending_motion()
        self._home_guard_trip = trip
        self._last_fault_was_hardware = True
        dump_path = self._dump_flight_recorder(
            reason=f"home_{trip}",
            state=state,
            snapshot=snapshot,
            alarm_state=alarm_state,
        )
        self._last_fault_context = {
            "motor_id": self._motor_id,
            "status_word": snapshot.status_word,
            "alarm_code": alarm_state.alarm_code,
            "home_guard_trip": trip,
            "flight_recorder_path": dump_path,
        }
        self._logger.warning(
            "Homing seek stopped by its guard",
            extra={
                "motor_id": self._motor_id,
                "trip": trip,
                "elapsed": time.monotonic() - state.start_time,
                "overtravel_limit_mm": self._home_overtravel_limit_mm(),
                "flight_recorder_path": dump_path,
            },
        )
        self._status = MotorStatus.FAULT
        self._hard_stopped = True
        self._is_homed = False
        return MotorStatus.FAULT

    def _is_completion_stable(self, state: MotionWaitState, homing: bool) -> bool:
        # A complete bit read before the drive starts a new move is stale, so completion only
        # counts once the axis moved during this wait or 0.5s passed. An axis already standing on
        # its target finished the move before this wait began (a flying pass watches the whole
        # move itself), so making it wait out the 0.5s gains nothing. Homing has no absolute
        # target, so a leftover _target_pos must never end a homing wait early.
        if state.has_moved is True:
            return True

        if (
            homing is False
            and self._target_pos is not None
            and self._cur_pos is not None
            and abs(self._cur_pos - self._target_pos) <= SETTLED_ON_TARGET_TOLERANCE_MM
        ):
            return True

        return time.monotonic() - state.start_time > 0.5

    def _clear_pending_motion(self) -> None:
        self._pending_motion = None
        self._target_pos = None

    async def _stop_and_clear_motion(self) -> None:
        try:
            await self.stop()
        finally:
            self._clear_pending_motion()

    def _is_move_cancelled(self, should_abort: Callable[[], bool] | None) -> bool:
        current_task = asyncio.current_task()

        if should_abort is not None and should_abort() is True:
            return True

        return current_task is not None and current_task.cancelling() > 0

    def _trip_bus_unresponsive(
        self, state: MotionWaitState, error: BaseException | None
    ) -> None:
        """Report the axis's supervision as lost. In enforce the report trips the latch, and the
        loop's next abort check stops this axis like every other; without a reporter that trips,
        this axis fails on its own. Later stops to this axis stay bounded until it answers again."""
        if self._bus_watch_mode == "enforce":
            self._bus_silent = True
        self._report(
            "motion_bus_unresponsive",
            {
                "misses": state.bus_misses,
                "bound_s": self._bus_read_timeout_s,
                "error": None if error is None else str(error),
            },
        )
        if self._bus_watch_mode == "enforce" and self._abort_error() is None:
            raise MotorError(
                f"Motor {self._motor_id} stopped answering during a move ({state.bus_misses} reads)"
            )

    async def _stop_for_invariant_trip(self) -> None:
        """Stop a move an invariant tripped. A commanded stop keeps the frame, so the axis stays
        homed; it parks like a move refused on resume, since no resume will come. A stop that
        does not land (the bus is the problem) leaves the position untrusted instead."""
        self._logger.warning(
            "Motion stopped by an invariant trip",
            extra={
                "motor_id": self._motor_id,
                "position_mm": self._cur_pos,
                "target_mm": self._target_pos,
            },
        )
        try:
            await self._stop_and_clear_motion()
        except Exception as exc:
            self._logger.error(
                "Stop after an invariant trip failed",
                extra={"motor_id": self._motor_id},
                exc_info=exc,
            )
            self.invalidate_position()
            return
        if self._status not in TERMINAL_MOTOR_STATUSES:
            self._status = MotorStatus.STOPPED
        await self._park()

    async def _cancel_motion(self, *, homing: bool = False) -> None:
        if homing is True:
            self._should_skip_pre_home_once = True
            self._is_homed = False
            self._hard_stopped = True

        await self._stop_and_clear_motion()

    async def _read_motion_snapshot(self) -> MotionSnapshot:
        status_reg = getattr(self._params, "status_reg", 0x1003)
        status = await self._controller.read_holding_registers(
            self._motor_id, status_reg
        )

        if status is None:
            self._logger.error(
                "Failed to read motion status from motor",
                extra={"motor_id": self._motor_id},
            )

            raise MotorError(
                f"Failed to read motion status from motor {self._motor_id}"
            )

        complete_bit = getattr(self._params, "status_complete_bit", 5)
        fault_bit_num = getattr(self._params, "status_fault_bit", 0)
        complete = bool(status & (1 << complete_bit))
        fault_bit = (
            bool(status & (1 << fault_bit_num)) if fault_bit_num is not None else False
        )

        return MotionSnapshot(
            status_word=status,
            is_complete=complete,
            has_fault_bit=fault_bit,
        )

    async def _update_motion_progress(self, state: MotionWaitState) -> float | None:
        await self.get_position()
        now = time.monotonic()
        position_delta = None

        if state.last_pos is not None and self._cur_pos is not None:
            position_delta = self._cur_pos - state.last_pos

            if self._is_position_progress(position_delta) is True:
                state.last_movement_time = now
                state.has_moved = True

        state.last_pos = self._cur_pos

        return position_delta

    async def _recheck_motion_guard(self, target_mm: float | None) -> None:
        """Rerun the guard after a start-of-motion safety wait: with the door open someone may
        have pushed an axis out of clearance. The refusal propagates unwrapped, as before the wait."""
        if self._motion_guard is None:
            return
        try:
            await self._motion_guard(target_mm)
        except Exception as refusal:
            refusal.motion_guard_refusal = True
            raise

    async def _wait_for_safety_clear(self, operation: str, **fields: Any) -> bool:
        """Return whether motion actually waited on a blocked interlock. wait_clear() has no
        timeout, so these lines are the only trace of a motion (and any lock its caller holds)
        parked on a blocked interlock."""
        safety = self._safety
        if not safety.blocked:
            await safety.wait_clear()
            return False

        extra = {
            "motor_id": self._motor_id,
            "motor_name": getattr(self._params, "motor_name", None),
            "operation": operation,
            "position_mm": self._cur_pos,
            **fields,
        }
        started = time.monotonic()
        self._logger.info(
            "Motion waiting for the safety interlock to clear", extra=extra
        )
        try:
            await safety.wait_clear()
        except asyncio.CancelledError:
            self._logger.info(
                "Motion cancelled while waiting for the safety interlock",
                extra={**extra, "waited_s": round(time.monotonic() - started, 3)},
            )
            raise
        self._logger.info(
            "Motion resumed after the safety interlock cleared",
            extra={**extra, "waited_s": round(time.monotonic() - started, 3)},
        )
        return True

    async def _pause_for_safety_if_needed(
        self, state: MotionWaitState, *, homing: bool = False
    ) -> bool:
        if not self._safety or not self._safety.blocked:
            return False

        pause_started = time.monotonic()

        self._logger.info(
            "Safety guard stop",
            extra={"motor_id": self._motor_id, "position_mm": self._cur_pos},
        )

        await self.stop()
        if self._status in TERMINAL_MOTOR_STATUSES:
            self._clear_pending_motion()
            self._hard_stopped = True
            self._is_homed = False
            raise MotorError(
                f"Motor {self._motor_id} entered terminal state while paused for safety: "
                f"{self._status.name}"
            )

        await self._wait_for_safety_clear("home" if homing else "move")

        if self._status in TERMINAL_MOTOR_STATUSES:
            self._clear_pending_motion()
            self._hard_stopped = True
            self._is_homed = False
            raise MotorError(
                f"Motor {self._motor_id} entered terminal state while waiting for safety to clear: "
                f"{self._status.name}"
            )

        if self._pending_motion and (abort := self._abort_error()) is not None:
            # An invariant tripped during the pause (a tray pulled off while someone reached in).
            self._clear_pending_motion()
            self._status = MotorStatus.STOPPED
            await self._park()
            raise abort

        if self._pending_motion:
            self._logger.info(
                "Safety guard resume",
                extra={
                    "motor_id": self._motor_id,
                    "position_mm": self._cur_pos,
                    "paused_s": time.monotonic() - pause_started,
                },
            )

            if self._motion_guard is not None:
                # The pause may have outlasted the clearance the move started with.
                try:
                    await self._motion_guard(self._target_pos)
                except Exception as refusal:
                    self._clear_pending_motion()
                    self._status = MotorStatus.STOPPED
                    # stop() kept the drive enabled for the resume that will not come.
                    await self._park()
                    raise MotionGuardRefusedResume(
                        f"Motor {self._motor_id} did not resume after the safety pause: {refusal}"
                    ) from refusal

            await self._pending_motion()

        else:
            # Nothing to restart. A relative jog cannot be re-triggered from where
            # it stopped without travelling the full distance again, so the caller
            # has to be told the move was interrupted rather than shown the drive's
            # path-complete bit for a move that was stopped halfway.
            self._safety_interrupted_move = True

        state.reset(time.monotonic())

        return True

    async def _finish_completed_move(
        self,
        homing: bool,
        state: MotionWaitState,
    ) -> MotorStatus:
        await self.stop()
        self._pending_motion = None
        settled: dict[str, Any] = {}

        if self._status in TERMINAL_MOTOR_STATUSES:
            self._target_pos = None
            return self._status

        if self._target_pos is not None:
            current_pos = await self.get_position()
            self._settled_pos = current_pos

            if self._status in TERMINAL_MOTOR_STATUSES:
                self._target_pos = None
                return self._status

            position_error = abs(current_pos - self._target_pos)

            if position_error > POSITION_TOLERANCE_MM:
                self._logger.warning(
                    "Motor stopped away from target",
                    extra={
                        "motor_id": self._motor_id,
                        "target_mm": self._target_pos,
                        "position_mm": current_pos,
                        "position_error_mm": position_error,
                        "tolerance_mm": POSITION_TOLERANCE_MM,
                    },
                )
                self._target_pos = None
                self._status = MotorStatus.FAULT
                self._hard_stopped = True
                self._is_homed = False
                self._dump_flight_recorder(
                    reason="position_error",
                    state=state,
                )
                return MotorStatus.FAULT

            if homing is False and self._window_diagnostics_enabled is True:
                settled = await self._settled_move_diagnostics(current_pos)

        self._target_pos = None
        if self._status in TERMINAL_MOTOR_STATUSES:
            return self._status

        self._status = MotorStatus.STOPPED
        self._hard_stopped = False

        # Homing parks in home(), after the trip clear and zero write -- register
        # writes with no motion that want the drive enabled.
        if homing is False:
            # A parked axis (y) gets no held target, even inside hold_enabled: its re-moves
            # correct its settle error and keep running as before.
            if self._park_when_idle is False:
                self._held_pulse = self._move_pulse
            await self._park()

        elapsed = time.monotonic() - state.start_time
        loop_period_ms = round(elapsed / max(state.iterations, 1) * 1000, 1)
        summary = self._diagnostic_move_summary()
        # INFO: elapsed, loop period and following error per move; incident timelines rely on it.
        self._logger.info(
            "Motion complete",
            extra={
                "motor_id": self._motor_id,
                "homing": homing,
                "elapsed": elapsed,
                "has_moved": state.has_moved,
                "loop_period_ms": loop_period_ms,
                **summary,
                **settled,
            },
        )
        if settled:
            self._record_move_end(settled, summary, elapsed, loop_period_ms, state)

        return MotorStatus.STOPPED

    def _diagnostic_move_summary(self) -> dict[str, Any]:
        """Peaks of this move's diagnostic samples; the recorder restarts at every move."""
        if self._diagnostics_enabled is False:
            if self._window_diagnostics_enabled is False:
                return {}
            samples = [
                (e.following_error_mm, e.logical_position_mm)
                for e in self._flight_recorder
                if e.following_error_mm is not None
            ]
            if not samples:
                return {"following_error_samples": 0}
            peak, at = max(samples, key=lambda sample: abs(sample[0]))
            return {
                "following_error_peak_mm": peak,
                "following_error_peak_position_mm": None
                if at is None
                else round(at, 3),
                "following_error_samples": len(samples),
            }
        errors = [
            e.following_error_mm
            for e in self._flight_recorder
            if e.following_error_mm is not None
        ]
        volts = [
            e.bus_voltage_v
            for e in self._flight_recorder
            if e.bus_voltage_v is not None
        ]
        return {
            "following_error_peak_mm": max(errors, key=abs) if errors else None,
            "bus_voltage_min_v": min(volts) if volts else None,
            "bus_voltage_max_v": max(volts) if volts else None,
        }

    async def _settled_move_diagnostics(self, current_pos: float) -> dict[str, Any]:
        """One following-error read at rest and the settled error; never fails the move."""
        try:
            target = self._target_pos
            return {
                "settled_mm": current_pos,
                "target_mm": target,
                "settled_error_mm": round(current_pos - target, 3),
                "settled_following_error_mm": await self._read_window_following_error(),
            }
        except Exception:
            self._logger.debug("Settled move diagnostics failed", exc_info=True)
            return {}

    def _record_move_end(
        self,
        settled: dict[str, Any],
        summary: dict[str, Any],
        elapsed: float,
        loop_period_ms: float,
        state: MotionWaitState,
    ) -> None:
        def mm(value: Any) -> Any:
            return round(value, 3) if isinstance(value, (int, float)) else None

        try:
            motion_log.MOTION_LOG.write(
                "move_end",
                motor_id=self._motor_id,
                motor_name=getattr(self._params, "motor_name", None),
                start=mm(self._move_start_position),
                target=mm(settled["target_mm"]),
                pos=mm(settled["settled_mm"]),
                err=settled["settled_error_mm"],
                fe=settled["settled_following_error_mm"],
                fe_pk=summary.get("following_error_peak_mm"),
                fe_pk_pos=summary.get("following_error_peak_position_mm"),
                n_fe=summary.get("following_error_samples"),
                n_torn=self._torn_following_error_reads or None,
                passes=state.iterations,
                ms=round(elapsed * 1000),
                loop_ms=loop_period_ms,
            )
        except Exception:
            self._logger.debug("move_end record failed", exc_info=True)

    async def _read_alarm_state(
        self,
        homing: bool,
        state: MotionWaitState,
    ) -> MotionAlarmState:
        alarm_code: int | None = None
        alarm_active = False

        try:
            alarm_code = await self.get_param("Current alarm")
            if alarm_code is not None and alarm_code != 0:
                if alarm_code == 32:
                    alarm_active = not homing and state.has_moved
                else:
                    alarm_active = True
        except Exception as alarm_exc:
            self._logger.warning(
                "Failed to read motor alarm register",
                extra={"motor_id": self._motor_id, "error": str(alarm_exc)},
                exc_info=alarm_exc,
            )

            raise

        return MotionAlarmState(alarm_code=alarm_code, is_active=alarm_active)

    def _is_homing_limit_stop(
        self,
        homing: bool,
        alarm_state: MotionAlarmState,
        state: MotionWaitState,
    ) -> bool:
        if not homing or alarm_state.alarm_code != 32:
            return False

        is_at_home_approach_target = False

        if self._cur_pos is not None:
            is_at_home_approach_target = self._is_at_home_approach_target(
                float(self._cur_pos)
            )

        return state.has_moved is True or is_at_home_approach_target is True

    async def _finish_homing_limit_stop(
        self,
        snapshot: MotionSnapshot,
        alarm_state: MotionAlarmState,
        state: MotionWaitState,
    ) -> MotorStatus:
        await self._stop_and_clear_motion()
        status = (
            self._status
            if self._status in TERMINAL_MOTOR_STATUSES
            else MotorStatus.STOPPED
        )

        self._logger.warning(
            "Limit stop detected during homing",
            extra={
                "motor_id": self._motor_id,
                "elapsed": time.monotonic() - state.start_time,
                "status_word": snapshot.status_word,
                "alarm_code": alarm_state.alarm_code,
            },
        )

        return status

    def _is_position_progress(self, position_delta: float | None) -> bool:
        return position_delta is not None and position_delta != 0

    def _detect_motion_fault(
        self,
        snapshot: MotionSnapshot,
        alarm_state: MotionAlarmState,
        state: MotionWaitState,
        position_delta: float | None,
    ) -> MotionFaultState:
        now = time.monotonic()
        did_observe_progress = self._is_position_progress(position_delta)
        no_progress = (
            did_observe_progress is False
            and not state.has_moved
            and (now - state.start_time > max(2.0, self._stall_timeout * 6))
        )
        stall_detected = (
            did_observe_progress is False
            and state.has_moved
            and (now - state.last_movement_time > self._stall_timeout)
        )
        fault = bool(
            snapshot.has_fault_bit
            or alarm_state.is_active
            or stall_detected
            or no_progress
            or self._simulated_fault
        )

        return MotionFaultState(
            is_fault=fault,
            stall_detected=stall_detected,
            no_progress=no_progress,
        )

    def _is_software_motion_fault_only(
        self,
        snapshot: MotionSnapshot,
        alarm_state: MotionAlarmState,
        fault_state: MotionFaultState,
    ) -> bool:
        if fault_state.is_fault is False:
            return False

        if (
            snapshot.has_fault_bit is True
            or alarm_state.is_active is True
            or self._simulated_fault is True
        ):
            return False

        return fault_state.stall_detected is True or fault_state.no_progress is True

    async def _did_observe_progress_on_fresh_read(self, state: MotionWaitState) -> bool:
        previous_pos = state.last_pos

        await asyncio.sleep(SOFTWARE_STALL_CONFIRM_DELAY_S)
        await self.get_position()

        now = time.monotonic()
        position_delta = None

        if previous_pos is not None and self._cur_pos is not None:
            position_delta = self._cur_pos - previous_pos

        state.last_pos = self._cur_pos

        if self._is_position_progress(position_delta) is False:
            return False

        state.last_movement_time = now
        state.has_moved = True
        self._record_flight_snapshot(None, None, state, position_delta)

        self._logger.debug(
            "Software stall avoided after fresh position read",
            extra={
                "motor_id": self._motor_id,
                "position_mm": self._cur_pos,
                "position_delta_mm": position_delta,
                "stall_timeout_s": self._stall_timeout,
            },
        )

        return True

    async def _finish_fault(
        self,
        homing: bool,
        snapshot: MotionSnapshot,
        alarm_state: MotionAlarmState,
        fault_state: MotionFaultState,
        state: MotionWaitState,
    ) -> MotorStatus:
        await self.stop()
        terminal_status = (
            self._status
            if self._status in TERMINAL_MOTOR_STATUSES
            else MotorStatus.FAULT
        )
        dump_path = self._dump_flight_recorder(
            reason="fault",
            state=state,
            snapshot=snapshot,
            alarm_state=alarm_state,
            fault_state=fault_state,
        )
        # Alarm 32 with the fault bit is how these drives report any stop during a homing seek,
        # the guard's stop included (lb4a-3: status word 65), not a drive fault.
        self._last_fault_was_hardware = not self._is_software_motion_fault_only(
            snapshot, alarm_state, fault_state
        ) and not (homing and alarm_state.alarm_code == 32)
        self._last_fault_context = {
            "motor_id": self._motor_id,
            "status_word": snapshot.status_word,
            "alarm_code": alarm_state.alarm_code,
            "stall_detected": fault_state.stall_detected,
            "no_progress": fault_state.no_progress,
            "safety_blocked": bool(self._safety and self._safety.blocked),
            "flight_recorder_path": dump_path,
        }

        if homing:
            self._clear_pending_motion()

            self._logger.warning(
                "Fault/stall detected during homing",
                extra={
                    "motor_id": self._motor_id,
                    "elapsed": time.monotonic() - state.start_time,
                    "status_word": snapshot.status_word,
                    "alarm_code": alarm_state.alarm_code,
                    "stall_detected": fault_state.stall_detected,
                    "no_progress": fault_state.no_progress,
                    "seconds_since_progress": time.monotonic()
                    - state.last_movement_time,
                    "position_mm": self._cur_pos,
                    "target_mm": self._target_pos,
                    "flight_recorder_path": dump_path,
                },
            )

            self._status = terminal_status
            self._hard_stopped = True
            self._is_homed = False

            return terminal_status

        fault_type = "Simulated fault" if self._simulated_fault else "Fault"
        target_pos = self._target_pos
        current_pos = self._cur_pos
        target_error = (
            None
            if target_pos is None or current_pos is None
            else target_pos - current_pos
        )

        self._logger.warning(
            f"{fault_type} detected - stopping motor, manual intervention required",
            extra={
                "motor_id": self._motor_id,
                "homing": homing,
                "status_word": snapshot.status_word,
                "position_mm": current_pos,
                "target_mm": target_pos,
                "target_error_mm": target_error,
                "alarm_code": alarm_state.alarm_code,
                "stall_detected": fault_state.stall_detected,
                "no_progress": fault_state.no_progress,
                "seconds_since_progress": time.monotonic() - state.last_movement_time,
                "stall_timeout_s": self._stall_timeout,
                "simulated": self._simulated_fault,
                "flight_recorder_path": dump_path,
                "run_id": self._diagnostic_run_id,
            },
        )

        self._target_pos = None
        self._pending_motion = None
        self._status = terminal_status
        self._hard_stopped = True
        self._is_homed = False

        return terminal_status

    async def _finish_timeout(
        self,
        timeout: float,
        homing: bool,
        state: MotionWaitState,
    ) -> MotorStatus:
        await self.stop()
        terminal_status = (
            self._status
            if self._status in TERMINAL_MOTOR_STATUSES
            else MotorStatus.TIMEOUT
        )
        target_pos = self._target_pos
        current_pos = self._cur_pos
        dump_path = self._dump_flight_recorder(
            reason="timeout",
            state=state,
        )

        self._logger.error(
            "Motion timeout",
            extra={
                "motor_id": self._motor_id,
                "timeout": timeout,
                "homing": homing,
                "elapsed": time.monotonic() - state.start_time,
                "position_mm": current_pos,
                "target_mm": target_pos,
                "seconds_since_progress": time.monotonic() - state.last_movement_time,
                "flight_recorder_path": dump_path,
                "run_id": self._diagnostic_run_id,
            },
        )
        self._clear_pending_motion()
        self._status = terminal_status
        self._hard_stopped = True
        self._is_homed = False

        return terminal_status

    # ------------------------------------------------------------------ #
    #  Homing internals
    # ------------------------------------------------------------------ #

    def _get_home_direction(self) -> int:
        return (
            int(self._params.dr)
            ^ 1
            ^ (1 if self._is_physical_mapping_inverted() else 0)
        )

    async def _prepare_home_motion(self, rpm: int, direction: int) -> None:
        await self.set_param("Control word", 0x1111)
        await self._reset_alarm_history("home_start")
        await self._controller.write_single_register(self._motor_id, 0x6000, 0x0000)
        self._status = MotorStatus.STOPPED
        await self.set_param("Motion of Path 0", 0x2)
        await self.set_param("Motor direction", direction)
        await self.set_param("Velocity", rpm)

    async def _start_path_zero(self) -> None:
        self._clear_pending_motion()
        self._held_pulse = None
        self._move_pulse = None
        await self._verify_brake_output_before_motion_trigger()
        await self._enable_for_motion()
        self._settled_pos = None
        try:
            # The homing seek's ramp is not known here: it holds the other heavy axes in full.
            async with motion_start.start_slot(self.motor_name):
                await self._controller.write_single_register(
                    self._motor_id,
                    motor_helpers.TRIGGER,
                    0x10,
                )
        except asyncio.CancelledError:
            # The trigger may have landed; no wait_for_move is watching yet, so stop the drive.
            await asyncio.shield(self._cancel_motion(homing=True))
            raise
        except Exception as trigger_exc:
            # A write that raised can still have reached the drive and started an unwatched seek:
            # drop the coordinates, stop it, and report the trigger failure itself.
            self.invalidate_position()
            self._should_skip_pre_home_once = True
            self._clear_pending_motion()
            stop_exc = await self._stop_to_completion()
            if stop_exc is not None:
                self._logger.error(
                    "Failed to stop motor after a failed homing trigger",
                    extra={"motor_id": self._motor_id, "error": str(stop_exc)},
                    exc_info=stop_exc,
                )
            current = asyncio.current_task()
            if stop_exc is None and current is not None and current.cancelling() > 0:
                raise asyncio.CancelledError() from trigger_exc
            raise
        self._status = MotorStatus.MOVING

    async def _set_zero_position(self) -> None:
        self._held_pulse = None
        await self._controller.write_single_register(
            self._motor_id,
            motor_helpers.TRIGGER,
            0x21,
        )

    async def _restore_following_error_limit(self) -> None:
        limit = int(getattr(self._params, "max_following_error", 4000))
        await self.set_param("Allowed max position following error", limit)
        actual = await self.get_param("Allowed max position following error")
        if actual != limit:
            raise MotorConfigError(
                f"readback mismatch: configured={limit}, read={actual}"
            )

    async def _clear_homing_trip(self) -> None:
        """Clear the homing trip, then wait for no alarm, no motion and 0x6002 ready."""
        await self.move_config()

        deadline = time.monotonic() + ZERO_SETTLE_TIMEOUT_S
        while True:
            status = await self.get_param("Motion status")
            alarm = await self.get_param("Current alarm")
            trigger = await self._controller.read_holding_registers(
                self._motor_id, motor_helpers.TRIGGER
            )

            settled = (
                alarm == 0
                and not status & (1 << MOTION_STATUS_FAULT_BIT)
                and not status & (1 << MOTION_STATUS_RUNNING_BIT)
                and trigger & TRIGGER_READY_MASK == 0
            )
            if settled:
                return

            if time.monotonic() > deadline:
                raise MotorError(
                    f"Motor {self._motor_id} did not settle before zeroing: "
                    f"status=0x{status:04X}, alarm=0x{alarm:04X}, trigger=0x{trigger:04X}"
                )

            await asyncio.sleep(ZERO_SETTLE_POLL_S)

    async def _settle_reference_after_home(self) -> None:
        """Homing clears the continuity reference; take it again where the axis parked, so a push
        during the idle after the home is caught at the next move. A failed read leaves it unset
        and does not fail the home."""
        self._settled_pos = None
        if self._position_jump_mm is None:
            return
        try:
            self._settled_pos = await self.get_position(strict=True)
        except Exception as exc:
            self._logger.warning(
                "Position reference read after home failed; continuity check skipped until the next settled move",
                extra={"motor_id": self._motor_id},
                exc_info=exc,
            )

    async def _verify_zero_position(self) -> None:
        """Fail homing if the drive did not accept the 0x21 zero."""
        deadline = time.monotonic() + ZERO_SETTLE_TIMEOUT_S
        while True:
            position = await self.get_position()
            if abs(position) <= ZERO_TOLERANCE_MM:
                self._settled_pos = position
                return

            if time.monotonic() > deadline:
                raise MotorError(
                    f"Motor {self._motor_id} zero did not take: position={position:.3f} mm"
                )

            await asyncio.sleep(ZERO_SETTLE_POLL_S)

    async def _set_and_verify_peak_current(self, value: int) -> None:
        peak_current = int(value)
        if peak_current <= 0:
            raise MotorConfigError("Peak current must be greater than zero")

        self._written_peak_current = None
        await self.set_param("Peak current", peak_current)
        actual_peak_current = await self.get_param("Peak current")
        if actual_peak_current != peak_current:
            raise MotorConfigError(
                f"Motor {self._motor_id} peak current readback mismatch: "
                f"configured={peak_current}, read={actual_peak_current}"
            )
        self._written_peak_current = peak_current

    @property
    def _descent_peak_current(self) -> int | None:
        """Pr5.00 for downward moves on a parked (gravity) axis; None runs every move at Ip."""
        if self._park_when_idle is False:
            return None
        descent = getattr(self._params, "descent_Ip", None)
        return None if descent is None else int(descent)

    async def _apply_move_peak_current(self, delta_mm: float | None) -> None:
        """Write and read back Pr5.00 for the next move: the descent current going down, Ip otherwise.

        Lowering Y only has to brake the load, so it runs at the descent current to limit the
        force on anything under the carriage; lifting needs Ip (lb4a-9 with 5 kg: descent clean
        down to 2.0 A, lift stalled at 2.5 A). Unknown direction gets Ip. Written on every move,
        not cached, because a drive power cycle reverts Pr5.00 to its EEPROM value. A failed
        write raises before the axis is enabled, so the move never runs at the wrong current.
        Trial overrides and held (energised) sequences keep the current they set.
        """
        await self._retry_failed_trial_restore()
        descent = self._descent_peak_current
        if (
            descent is None
            or self._peak_current_override is not None
            or self._hold_enabled is True
        ):
            return
        going_down = delta_mm is not None and delta_mm < 0
        await self._set_and_verify_peak_current(
            descent if going_down else int(self._params.Ip)
        )

    def following_error_counts(self, limit_mm: float) -> int:
        """Pr0.05 value for a following-error limit in mm: encoder counts, per the manual."""
        cpr = int(getattr(self._params, "encoder_resolution_cpr", 4000))
        return round(limit_mm / self._params.mpr * cpr)

    async def _arm_following_error_trip(
        self, limit_mm: float = HOME_FOLLOWING_ERROR_MM
    ) -> None:
        """Pr4.22 bit2 on, Pr0.05 = limit_mm in encoder counts."""
        counts = self.following_error_counts(limit_mm)
        if not 0 < counts <= 0xFFFF:
            raise MotorConfigError(
                f"Following-error limit out of range: {counts} counts"
            )

        detection = await self.get_param("Alarm detection")
        settings = {
            "Alarm detection": detection | (1 << ALARM_DETECT_FOLLOWING_ERROR_BIT),
            "Allowed max position following error": counts,
        }

        for name, value in settings.items():
            await self.set_param(name, value)

        for name, value in settings.items():
            actual = await self.get_param(name)
            if actual != value:
                raise MotorConfigError(
                    f"Motor {self._motor_id} {name} readback mismatch: "
                    f"configured={value}, read={actual}"
                )

    # ------------------------------------------------------------------ #
    #  Drive tests (development only)
    # ------------------------------------------------------------------ #

    @asynccontextmanager
    async def trace_following_error(self):
        """Record the drive's live following error on every wait-loop sample until exit.

        Costs one extra bounded read per sample while open and none otherwise. A failed read
        (at most one 0.1 s timeout) marks the trace and ends the sampling; it never fails the move.
        """
        trace = FollowingErrorTrace()
        self._following_error_trace = trace
        try:
            yield trace
        finally:
            self._following_error_trace = None

    async def _read_following_error_for_trace(self, state: MotionWaitState) -> None:
        trace = self._following_error_trace
        if trace is None or trace.read_failed is True:
            return

        try:
            registers = await self._controller.read_holding_register_block(
                self._motor_id,
                FOLLOWING_ERROR_TRACE_REGISTER,
                count=6,
                attempts=1,
                modbus_retries=0,
                modbus_timeout_s=FOLLOWING_ERROR_TRACE_READ_TIMEOUT_S,
            )
            following_error, profile_position, feedback_position = (
                self._decode_raw_position(registers[index], registers[index + 1])
                for index in (0, 2, 4)
            )
        except Exception as exc:
            trace.read_failed = True
            self._logger.warning(
                "Following-error trace read failed; tracing stopped for this trial",
                extra={"motor_id": self._motor_id},
                exc_info=exc,
            )
            return

        trace.samples.append(
            FollowingErrorSample(
                elapsed_s=time.monotonic() - state.start_time,
                position_mm=self._cur_pos,
                raw_position=self._last_raw_position,
                following_error=following_error,
                profile_position=profile_position,
                feedback_position=feedback_position,
            )
        )

    @asynccontextmanager
    async def trial_drive_settings(
        self, *, peak_current: int, following_error_mm: float
    ):
        """Move at a reduced Pr5.00 behind a tight following-error trip, for current tests.

        Only on an axis that parks between moves, so every write lands with the load on the
        brake. Nothing is saved to EEPROM: a power cycle also restores the stored values. On
        exit, whatever happened inside, the axis parks first (a faulted move leaves it
        energised, and below holding current that is not holding), then the configured Ip and
        max_following_error come back with readback. A failed restore raises and refuses every
        later trial until the motor is configured again.
        """
        if self._park_when_idle is False:
            raise MotorConfigError(
                f"Motor {self._motor_id} does not park; trial settings refused"
            )
        if self._trial_restore_failed is True:
            raise MotorConfigError(
                f"Motor {self._motor_id} trial settings were not restored; reconfigure before another trial"
            )
        if not 0 < int(peak_current) <= int(self._params.Ip):
            raise MotorConfigError(
                f"Trial peak current {peak_current} outside 1..{int(self._params.Ip)} (0.1 A)"
            )
        if not following_error_mm > 0:
            raise MotorConfigError("Trial following-error limit must be positive")

        # Set before any write, so a failure part-way through applying still restores.
        self._trial_restore_failed = True
        try:
            await self.disable()
            await self._set_and_verify_peak_current(int(peak_current))
            self._peak_current_override = int(peak_current)
            await self._arm_following_error_trip(float(following_error_mm))
            yield
        finally:
            await self._restore_after_trial()

    async def _restore_after_trial(self) -> None:
        self._peak_current_override = None
        await self._park_after_trial()
        await self._set_and_verify_peak_current(int(self._params.Ip))
        await self._restore_following_error_limit()
        self._trial_restore_failed = False

    async def _retry_failed_trial_restore(self) -> None:
        """Put Ip and the following-error limit back before motion if a trial could not.

        A failed restore leaves the trial's Pr5.00 and trip on the drive, and nothing else
        rewrites them when descent_Ip is unset. Not while a trial runs (override set). A second
        failure raises, so the axis never moves on trial settings.
        """
        if (
            self._trial_restore_failed is False
            or self._peak_current_override is not None
        ):
            return

        self._logger.warning(
            "Retrying the restore of trial drive settings before motion",
            extra={"motor_id": self._motor_id},
        )
        try:
            await self._restore_after_trial()
        except Exception as exc:
            raise MotorConfigError(
                f"Motor {self._motor_id} trial settings could not be restored; refusing to move"
            ) from exc

    async def _park_after_trial(self) -> None:
        try:
            await self.disable()
        except Exception as e:
            self._logger.warning(
                "Failed to park motor after a trial; restoring settings anyway",
                extra={"motor_id": self._motor_id},
                exc_info=e,
            )

    def _get_home_approach_target_mm(self) -> float:
        backoff_mm = DEFAULT_HOME_APPROACH_BACKOFF_MM
        lower_lim = float(getattr(self._params, "lower_lim", 0.0))
        upper_lim = float(self._params.lim)

        if self._is_physical_mapping_inverted() is True:
            return max(lower_lim, upper_lim - backoff_mm)

        return min(upper_lim, max(lower_lim, lower_lim + backoff_mm))

    def _is_at_home_approach_target(self, position_mm: float) -> bool:
        target_mm = self._get_home_approach_target_mm()

        if self._is_physical_mapping_inverted() is True:
            return position_mm >= target_mm - HOME_APPROACH_TOLERANCE_MM

        return position_mm <= target_mm + HOME_APPROACH_TOLERANCE_MM

    def should_move_near_home_before_homing(self) -> bool:
        return getattr(self._params, "motor_name", None) != "stage"

    def _should_skip_pre_home_after_interrupted_homing(self) -> bool:
        if self._should_skip_pre_home_once is False:
            return False

        self._should_skip_pre_home_once = False
        self._logger.info(
            "Skipping pre-home approach after interrupted homing",
            extra={"motor_id": self._motor_id},
        )
        return True

    async def _move_near_home(self, rpm: int) -> bool:
        """Approach the backoff target; return whether the axis moved."""
        if self._should_skip_pre_home_after_interrupted_homing() is True:
            return False

        # An unhomed or provisionally homed drive cannot vouch for its coordinates, so a
        # positional approach at ret_rpm and full Ip could drive into the hard stop.
        if self._is_homed is False or self._is_home_provisional is True:
            return False

        target_mm = self._get_home_approach_target_mm()
        current_position_mm = await self.get_position()
        should_move_near_home = self.should_move_near_home_before_homing()

        if should_move_near_home is False:
            return False

        if self._is_at_home_approach_target(float(current_position_mm)) is True:
            return False

        await self._move_to_position(target_mm, rpm=rpm, homing=False)
        return True

    async def _move_away_from_home(self, distance_mm: float, rpm: int) -> None:
        if distance_mm <= 0:
            raise MotorConfigError("Pre-home clearance distance must be positive")

        logical_distance_mm = (
            -distance_mm
            if self._is_physical_mapping_inverted() is True
            else distance_mm
        )
        self._logger.info(
            "Starting pre-home clearance move",
            extra={
                "motor_id": self._motor_id,
                "motor_name": getattr(self._params, "motor_name", None),
                "distance_mm": logical_distance_mm,
                "rpm": rpm,
            },
        )
        # home() already ran the motion guard (or skipped it for a provisional unhomed seek).
        await self._jog(logical_distance_mm, rpm=rpm, homing=False)

    async def _restore_homing_overrides(
        self, restore_following_error: bool, restore_peak_current: int | None
    ) -> list[str]:
        # Every restore runs; a failure in one must not skip the next.
        restore_errors: list[str] = []

        if restore_following_error is True:
            try:
                await self._restore_following_error_limit()
            except Exception as restore_error:
                restore_errors.append(f"following error limit: {restore_error}")

        if restore_peak_current is not None:
            try:
                await self._set_and_verify_peak_current(restore_peak_current)
                self._logger.info(
                    "Restored peak current after temporary homing override",
                    extra={
                        "motor_id": self._motor_id,
                        "motor_name": getattr(self._params, "motor_name", None),
                        "peak_current": restore_peak_current,
                    },
                )
            except Exception as restore_error:
                restore_errors.append(
                    f"peak current to {restore_peak_current}: {restore_error}"
                )

        return restore_errors

    async def _settle_after_home(self, recheck_guard: bool = True) -> None:
        """Lift Y off its home stop and leave it there.

        On lb4a-4 the first climb after a home tripped alarm 32 at 75-101 mm
        whenever it went straight from the homed zero; any upward move first
        (1 mm was enough) cleared it, a downward one did not. On lb4a-5 returning
        to 0 after the lift still stalled the next move, so Y stays lifted.
        """
        rpm = self._params.home_rpm or self._params.ret_rpm
        await self._move_to_position(
            Y_HOME_SETTLE_LIFT_MM, rpm=rpm, recheck_guard=recheck_guard
        )

    async def _verify_home_limit_engaged(self) -> None:
        if self._home_limit_input is None:
            return

        deadline = time.monotonic() + HOME_LIMIT_VERIFY_TIMEOUT_S
        while True:
            if self._home_limit_input.read() is True:
                return

            if time.monotonic() >= deadline:
                break

            await asyncio.sleep(HOME_LIMIT_VERIFY_POLL_INTERVAL_S)

        self._is_homed = False
        self._hard_stopped = True
        raise MotorLimitError(
            f"Motor {self._motor_id} completed homing but limit switch "
            f"'{self._home_limit_input.name}' is not engaged"
        )

    async def _arm_homing_following_error_trip(self) -> None:
        try:
            await self._arm_following_error_trip()
        except Exception as e:
            raise MotorConfigError(f"Failed to arm following-error trip: {e!s}") from e

    async def _run_pre_home_approach(
        self, pre_home_clearance_mm: float | None, skip_pre_home_approach: bool
    ) -> bool:
        """Return whether the approach moved the axis near home."""
        try:
            if pre_home_clearance_mm is not None:
                await self._move_away_from_home(
                    pre_home_clearance_mm, self._params.ret_rpm
                )
            if skip_pre_home_approach is True:
                self._logger.warning(
                    "Skipping pre-home approach",
                    extra={
                        "motor_id": self._motor_id,
                        "motor_name": getattr(self._params, "motor_name", None),
                    },
                )
                return False
            return await self._move_near_home(self._params.ret_rpm)
        except Exception as e:
            if _is_guard_refusal(e):
                raise
            raise MotorConfigError(f"Failed during pre-home approach: {e!s}") from e

    def _should_seek_home_fast_first(
        self, approach_moved: bool, *, provisional: bool = False
    ) -> bool:
        # No approach and the switch open: the axis may be anywhere (after a drive power cycle
        # the counter reads 0 wherever it stands), so the slow seek could cover the whole travel.
        # Provisional homes may stop short on an obstruction and always seek at home_rpm.
        fast_rpm = getattr(self._params, "home_fast_rpm", None)
        if fast_rpm is None or approach_moved is True or provisional is True:
            return False
        try:
            return self.read_home_limit() is False
        except Exception:
            return False

    async def _seek_home_stop(
        self, rpm: int, home_dir: int, recheck_guard: bool = True
    ) -> MotorStatus:
        try:
            await self._prepare_home_motion(rpm, home_dir)
        except Exception as e:
            raise MotorConfigError(
                f"Failed to configure homing parameters: {e!s}"
            ) from e

        if (
            self._safety
            and await self._wait_for_safety_clear("home_seek") is True
            and recheck_guard
        ):
            await self._recheck_motion_guard(None)

        self._safety_interrupted_move = False
        self._last_fault_was_hardware = False
        try:
            await self._start_path_zero()
        except Exception as e:
            raise MotorError(f"Failed to start homing movement: {e!s}") from e

        t0 = time.monotonic()
        stop = await self.wait_for_move(timeout=MOTOR_HOME_TIMEOUT, homing=True)
        elapsed = time.monotonic() - t0

        if self._on_move_complete is not None:
            self._on_move_complete(elapsed)

        if self._consume_safety_stop(stop) is True:
            raise MotorSafetyStopError(
                f"Homing of motor {self._motor_id} was stopped by the safety guard and did not complete"
            )
        if stop == MotorStatus.FAULT:
            self._raise_home_fault()
        if stop != MotorStatus.STOPPED:
            self._is_homed = False
            raise MotorTimeoutError(f"Motor {self._motor_id} homing timed out")
        return stop

    def _consume_safety_stop(self, stop: MotorStatus) -> bool:
        safety_interrupted = self._safety_interrupted_move
        self._safety_interrupted_move = False
        if safety_interrupted is True and not (
            stop == MotorStatus.FAULT and self._last_fault_was_hardware
        ):
            # The pause stopped the drive short of its limit and the seek is not
            # restarted, so zeroing here would set home wherever the axis stopped.
            # A real drive fault after the pause falls through and still crashes.
            self._is_homed = False
            self._hard_stopped = True
            # The seek may have stopped on the limit with the counter off, so the next home
            # seeks from here: an approach to the backoff target would drive into the switch.
            self._should_skip_pre_home_once = True
            return True
        return False

    async def _zero_at_home(self, is_y_axis: bool, provisional: bool) -> None:
        if is_y_axis:
            await self._clear_homing_trip()

        try:
            await self._set_zero_position()
        except Exception as e:
            raise MotorError(f"Failed to set home position as zero: {e!s}") from e

        if is_y_axis:
            await self._verify_zero_position()
        else:
            # Keep the alarm-history reset here. Without it the zero is dropped (X,
            # rotate) or, zeroed after move_config, the next door open trips alarm
            # 32 at ~20 mm (lb4a-3, 2026-10-29). Homing is rare enough to pay its stall.
            await self.set_param("Control word", 0x1111)
            await self._reset_alarm_history("home_zeroed")
            await self.move_config()

        if provisional is False:
            await self._verify_home_limit_engaged()

    def _raise_home_fault(self) -> NoReturn:
        self._is_homed = False
        self._hard_stopped = True

        if self._home_guard_trip is not None:
            if self._home_guard_trip == "switch_overrun":
                detail = f"kept driving {HOME_LIMIT_OVERRUN_S:.0f} s after its home switch engaged"
            else:
                detail = f"turned more than {self._home_overtravel_limit_mm():.0f} mm, past its full travel"
            tripped = MotorError(f"Motor {self._motor_id} {detail} while homing")
            tripped.fault_context = self._last_fault_context
            raise tripped
        raise MotorError(f"Motor {self._motor_id} faulted during homing")

    def _report_home_failure(self, e: Exception, safety_stopped: bool) -> None:
        if isinstance(e, MotorTimeoutError):
            self._is_homed = False
        if safety_stopped is True:
            code = "homing_safety_stopped"
        elif isinstance(e, MotorTimeoutError):
            code = "homing_timeout"
        else:
            code = "homing_failed"
        self._emit_init("failed", detail="home", code=code)

    async def _restore_after_home(
        self,
        restore_following_error: bool,
        restore_peak_current: int | None,
        home_failed: bool,
        zero_rewritten: bool,
    ) -> None:
        if home_failed is True and zero_rewritten is True:
            # The drive zero was rewritten, so the previous home's coordinates no longer hold,
            # and the axis may rest on its limit: the next home seeks from here instead of
            # approaching a backoff target on that counter.
            self.invalidate_position()
            self._should_skip_pre_home_once = True

        restore_errors = await self._restore_homing_overrides(
            restore_following_error, restore_peak_current
        )

        if restore_errors:
            self._is_homed = False
            self._hard_stopped = True
            message = f"Failed to restore motor {self._motor_id} " + "; ".join(
                restore_errors
            )
            if home_failed is True:
                # Keep the homing failure as the reported cause.
                self._logger.warning(message, extra={"motor_id": self._motor_id})
            else:
                self._emit_init(
                    "failed", detail="home", code="motor_settings_restore_failed"
                )
                raise MotorConfigError(message)

    # ------------------------------------------------------------------ #
    #  Public homing API
    # ------------------------------------------------------------------ #

    async def home(
        self,
        pre_home_clearance_mm: float | None = None,
        *,
        skip_pre_home_approach: bool = False,
        homing_peak_current: int | None = None,
        provisional: bool = False,
    ) -> None:
        """`provisional` homes where the axis may stop short on an obstruction: it skips the home
        limit check, and the caller must home again verified. It also skips the motion guard, but
        only while the axis is unhomed (no coordinates to trust); a homed axis still runs it. It
        seeks from where the axis stands: the pre-home approach is an ordinary move that faults
        on the very obstruction the seek may stop on."""
        self._init_failure_reported = False
        guarded = provisional is False or self._is_homed is True
        if self._motion_guard is not None and guarded:
            await self._motion_guard(None)

        self._simulated_fault = False
        self._home_guard_trip = None
        restore_peak_current: int | None = None
        restore_following_error = False
        home_failed = False
        zero_rewritten = False

        try:
            self._is_homing = True
            self._emit_init("homing")
            await self._retry_failed_trial_restore()
            await self.clear_alarm()

            is_y_axis = getattr(self._params, "motor_name", None) == "y_axis"
            if is_y_axis:
                restore_following_error = True
                await self._arm_homing_following_error_trip()

            home_dir = self._get_home_direction()
            home_rpm = self._params.home_rpm or self._params.ret_rpm

            approach_moved = (
                False
                if provisional
                else await self._run_pre_home_approach(
                    pre_home_clearance_mm, skip_pre_home_approach
                )
            )

            # Wait before the homing overrides go on, so a blocked axis does not sit on them.
            if (
                self._safety
                and await self._wait_for_safety_clear("home") is True
                and guarded
            ):
                await self._recheck_motion_guard(None)

            # A caller's current wins, then the configured home_Ip; otherwise the seek runs down
            # to the home stop, so a parked axis seeks at its descent current.
            seek_peak_current = homing_peak_current
            if seek_peak_current is None:
                seek_peak_current = getattr(self._params, "home_Ip", None)
            if seek_peak_current is None:
                seek_peak_current = self._descent_peak_current
            if seek_peak_current is not None:
                restore_peak_current = int(self._params.Ip)
                self._logger.info(
                    "Applying temporary homing peak current",
                    extra={
                        "motor_id": self._motor_id,
                        "motor_name": getattr(self._params, "motor_name", None),
                        "homing_peak_current": int(seek_peak_current),
                        "restore_peak_current": restore_peak_current,
                    },
                )
                await self._set_and_verify_peak_current(int(seek_peak_current))

            if (
                self._should_seek_home_fast_first(
                    approach_moved, provisional=provisional
                )
                is True
            ):
                # Find the switch at home_fast_rpm, back off to the approach target, then take
                # the final stop at home_rpm like a routine home.
                fast_rpm = int(self._params.home_fast_rpm)
                self._logger.info(
                    "Seeking home switch fast before the final seek",
                    extra={"motor_id": self._motor_id, "rpm": fast_rpm},
                )
                await self._seek_home_stop(fast_rpm, home_dir, recheck_guard=guarded)
                zero_rewritten = True
                await self._zero_at_home(is_y_axis, provisional)
                await self._move_to_position(
                    self._get_home_approach_target_mm(), rpm=fast_rpm, homing=False
                )

            await self._seek_home_stop(home_rpm, home_dir, recheck_guard=guarded)
            zero_rewritten = True
            await self._zero_at_home(is_y_axis, provisional)

            if is_y_axis:
                restore_errors = await self._restore_homing_overrides(
                    restore_following_error, restore_peak_current
                )
                restore_following_error = False
                restore_peak_current = None
                if restore_errors:
                    self._is_homed = False
                    self._hard_stopped = True
                    raise MotorConfigError(
                        f"Failed to restore motor {self._motor_id} "
                        + "; ".join(restore_errors)
                    )
                await self._settle_after_home(recheck_guard=guarded)

            await self._park()
            await self._settle_reference_after_home()

            self._is_homed = True
            self._is_home_provisional = provisional
            self._hard_stopped = False
            self._should_skip_pre_home_once = False
            self._emit_init("ready")

        except asyncio.CancelledError:
            # A stop cancels the home mid-way. Without an end phase the motor would read as
            # homing until its next home, and the dev UI keeps homing prompts hidden while it does.
            home_failed = True
            self._emit_init("failed", detail="home", code="homing_stopped")
            raise
        except Exception as e:
            home_failed = True
            self._report_home_failure(e, isinstance(e, MotorSafetyStopError))
            if not isinstance(
                e, (MotorError, MotorConfigError, MotorTimeoutError)
            ) and not _is_guard_refusal(e):
                raise MotorError(f"Unexpected error during homing: {e!s}") from e
            raise
        finally:
            self._is_homing = False
            await self._restore_after_home(
                restore_following_error,
                restore_peak_current,
                home_failed,
                zero_rewritten,
            )

"""The cherry picker's tube gripper: the jaws that pick tubes, on an IC42 integrated stepper.

Ported from cherrypicker_app.py ("TubeGrip"). It has no fixed open and closed positions:
open and grip are collision-home runs (drive until the jaws stall, back off an offset, call
that position 0), and partial openings are relative moves as a percentage of the stroke that
home() measures. Behaviour is from the script and its hardware notes, unverified here.
"""

import logging
from collections.abc import Awaitable, Callable

from hardware.controller import SharedModbusController
from hardware.exceptions import ModbusError, MotorError, MotorTimeoutError
from hardware.motors.ic42_drive import DRIVE, Alarm, IC42Drive, describe

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorName,
    GripperPulses,
    JawDirection,
    PercentMove,
    RefusalCode,
    TubeGripperConfig,
    ZeroRef,
)
from openshelf_os.exceptions import MovementError

LOG = logging.getLogger(__name__)

NAME = CherryPickerMotorName.TUBE_GRIPPER
CRASH_TIMEOUT_S = 8.0
PULSES = GripperPulses()
# The gap between the jaws (with their mounts) at each end of the stroke home() measures:
# fully open, and fully closed, where the close crash stalls. The stroke is linear in between.
MAX_OPEN_MM = 19.0
CLOSED_GAP_MM = 10.0
STROKE_MM = MAX_OPEN_MM - CLOSED_GAP_MM
OPEN_TOLERANCE = 5 # 5 mm tolerance for open position to ensure the gripper is open
# How far release() opens the jaws from where they gripped: within the 4 mm a 15 mm tube
# leaves before the open stop, which a release must not reach (it would push and alarm).
RELEASE_MM = 2.0

class TubeGripper:
    """Opens, grips and partly opens the jaws, keeping track of what position 0 means.

    home() must run before move_to_percent(): it measures the stroke and which encoder sign
    opens the jaws. Not safe for concurrent commands: the caller serializes motion.
    """

    def __init__(self, controller: SharedModbusController, config: TubeGripperConfig) -> None:
        """Create the drive for `config.motor_id`, not yet homed. Nothing is sent until the
        first command."""
        self.config = config
        self.drive = IC42Drive(controller, config.motor_id, NAME, self._reference_lost)
        self.open_range: int | None = None
        self.close_range: int | None = None
        self.open_sign: int | None = None  # which encoder sign is "open" from a closed 0
        self.zero_ref: ZeroRef | None = None  # what position 0 means since the last crash

    @property
    def is_homed(self) -> bool:
        """Whether home() has measured the stroke and open direction since the last restart."""
        return self.open_range is not None and self.open_sign is not None

    def percent_closed(self, position: int) -> float | None:
        """`position` (encoder pulses) as a share of the measured stroke, 0 open and 100 closed:
        the inverse of move_to_percent()'s target. None unless homed with position 0 meaning
        closed, since only then does a position say how far the jaws are open."""
        if self.open_range is None or self.open_sign is None or self.zero_ref != ZeroRef.CLOSED:
            return None
        return 100.0 * (1.0 - position / (self.open_sign * self.open_range))

    def invalidate(self) -> None:
        """Forget the measured stroke, so move_to_percent waits for a new home()."""
        self.open_range = self.close_range = self.open_sign = None
        self.zero_ref = None

    def _reference_lost(self, restart: bool) -> None:
        """Drive callback: a restart can reset the encoder count, so forget the stroke; a
        release only leaves position 0 meaning nothing known."""
        if restart:
            self.invalidate()
        else:
            self.zero_ref = None

    # Collision-home runs

    async def crash_open(self) -> None:
        """Start a full-torque crash into the open stop. Returns once it is accepted."""
        self.zero_ref = None
        await self.drive.collision_home(
            JawDirection.OPEN, self.config.open_offset_pulses, DRIVE.max_torque_level
        )

    async def crash_close(self, force_pct: int | None = None) -> None:
        """Start a crash closed at `force_pct` (default grip_force_pct) of full torque, which
        stops against a tube or the closed stop. Returns once it is accepted."""
        pct = self.config.grip_force_pct if force_pct is None else force_pct
        self.zero_ref = None
        await self.drive.collision_home(
            JawDirection.CLOSE, self.config.close_offset_pulses, int(pct) * DRIVE.max_torque_level // 100
        )

    async def grip(self, force_pct: int | None = None) -> None:
        """Close on a tube with a torque-limited crash and wait for the jaws to stall. A crash
        senses the tube; a percent move would only drive to a position. The crash makes the
        stall point 0, so position 0 is then the tube (ZeroRef.TUBE), not the closed stop.
        Refused with GRIPPER_ALARM, before anything is sent, while the drive is in alarm: it
        would ignore the crash and the frozen position would read as a grip."""
        await self._require_no_alarm()
        await self.crash_close(force_pct)
        _final, settled = await self.drive.wait_until_settled(CRASH_TIMEOUT_S)
        if not settled:
            raise MotorTimeoutError(f"{NAME} grip never stalled ({await self.drive.diag()})")
        self.zero_ref = ZeroRef.TUBE

    async def open_fully(self) -> None:
        """Open the jaws all the way with a full-torque crash into the open stop, which stops
        itself there wherever position 0 is, and wait for it to settle. Drops anything held.
        Refused with GRIPPER_ALARM while the drive is in alarm."""
        await self._require_no_alarm()
        await self.crash_open()
        _final, settled = await self.drive.wait_until_settled(CRASH_TIMEOUT_S)
        if not settled:
            raise MotorTimeoutError(f"{NAME} open never settled ({await self.drive.diag()})")
        self.zero_ref = ZeroRef.OPEN

    async def release(self) -> PercentMove:
        """Let go of a gripped tube by opening the jaws RELEASE_MM from where they are:
        a relative move, so it holds whatever position 0 means (after grip(), the tube). Needs
        home() for the pulses per mm. Refused with GRIPPER_ALARM while the drive is in alarm,
        and raised the same way if the release pushes into the open stop and the drive alarms
        (see _finish_open)."""
        if self.open_range is None or self.open_sign is None:
            raise MovementError(f"{NAME} is not homed")
        await self._require_no_alarm()
        delta = self.open_sign * round(RELEASE_MM * self.open_range / STROKE_MM)
        start = await self.drive.read_position()
        timeout_s = max(3.0, abs(delta) / 300.0 + 2.0)
        await self.drive.move_relative(delta, self.config.jog_rpm)
        final, settled = await self.drive.wait_until_settled(timeout_s)
        move = PercentMove(start=start, target=start + delta, final=final, settled=settled)
        await self._finish_open(move)
        return move

    async def _require_no_alarm(self) -> None:
        """Refuse with GRIPPER_ALARM while the drive has an alarm latched: it ignores moves
        and crashes until a restart, so a command would do nothing and read as done. home()
        restarts it."""
        code = await self.drive.alarm_code(bounded=True)
        if code != Alarm.NORMAL:
            raise CherryPickerRefusal(
                RefusalCode.GRIPPER_ALARM,
                f"{NAME} drive alarm {describe(code, Alarm)}; home the tube gripper to clear it",
            )

    async def _measure(self, crash: Callable[[], Awaitable[None]]) -> tuple[int, int]:
        """Start `crash` and watch it to the end. Returns (largest |position| seen, that
        position with its sign)."""
        await crash()
        return await self.drive.observe_peak(CRASH_TIMEOUT_S)

    async def _measure_moved(
        self, crash: Callable[[], Awaitable[None]], label: str
    ) -> tuple[int, int]:
        """_measure, failing when the jaws did not move: otherwise a frozen position is
        recorded as the stroke."""
        start = await self.drive.read_position()
        peak, peak_signed = await self._measure(crash)
        end = await self.drive.read_position()
        if abs(end - start) <= PULSES.min_stroke and abs(peak - abs(start)) <= PULSES.min_stroke:
            raise MotorError(
                f"{NAME} home failed at {label}: jaws did not move "
                f"(position stayed at {start}; {await self.drive.diag()})"
            )
        return peak, peak_signed

    async def home(self) -> None:
        """Clear any alarm or stuck move, then open, close, open (measuring the stroke and
        its sign from the closed 0) and close, so it ends with a closed reference. Drops
        anything in the jaws."""
        self.invalidate()
        await self.drive.reset_if_alarmed()
        await self.drive.clear_stuck_move()
        try:
            await self.drive.clear_soft_pos_limit()
        except (MotorError, ModbusError) as exc:
            # Crashes do not depend on it; percent moves may silently no-op until it is cleared.
            LOG.warning("%s could not clear its soft position limit", NAME, exc_info=exc)

        await self._measure(self.crash_open)
        self.zero_ref = ZeroRef.OPEN
        self.close_range, _ = await self._measure_moved(self.crash_close, "close")
        self.zero_ref = ZeroRef.CLOSED
        open_peak, open_signed = await self._measure_moved(self.crash_open, "open")
        self.zero_ref = ZeroRef.OPEN
        self.close_range, _ = await self._measure_moved(self.crash_close, "final close")
        self.open_range = open_peak
        self.open_sign = 1 if open_signed >= 0 else -1
        self.zero_ref = ZeroRef.CLOSED
        LOG.info(
            "%s homed: close=%s, open=%s pulses, open sign %+d",
            NAME, self.close_range, self.open_range, self.open_sign,
        )

    # Percent moves

    async def move_to_percent(self, percent: float, rpm: float | None = None) -> PercentMove:
        """Move the jaws to `percent` of the measured stroke (0 open, 100 closed). Needs
        home(). Crashes closed first if position 0 no longer means closed."""
        if self.open_range is None or self.open_sign is None:
            raise MovementError(f"{NAME} is not homed")
        await self._require_no_alarm()
        if self.zero_ref == ZeroRef.TUBE:
            # 0 is a grip's stall point: crashing closed from here would only stall on the tube
            # again, so open it first (dropping it); the close below then finds the stop.
            await self._measure(self.crash_open)
        if self.zero_ref != ZeroRef.CLOSED:
            self.close_range, _ = await self._measure(self.crash_close)
            self.zero_ref = ZeroRef.CLOSED

        pct = max(0.0, min(100.0, float(percent)))
        target = int(self.open_sign * self.open_range * (1.0 - pct / 100.0))
        start = await self.drive.read_position()
        delta = target - start
        # ~680 pulses/s seen at jog speed; 300 keeps the wait on the long side.
        timeout_s = max(3.0, abs(delta) / 300.0 + 2.0)
        try:
            await self.drive.move_relative(delta, self.config.jog_rpm if rpm is None else rpm)
        except ModbusError as exc:
            # The relative move is never re-sent, but it may have landed: let it finish so the
            # caller does not command the jaws while they still move.
            await self.drive.wait_until_settled(timeout_s)
            raise MotorError(f"{NAME} move command failed; the jaws may have moved") from exc

        final, settled = await self.drive.wait_until_settled(timeout_s)
        if not settled:
            # Cut torque rather than trust a position read mid-motion.
            await self.drive.cut_torque()
            try:
                final = await self.drive.read_position()
            except ModbusError:
                pass
        if (
            abs(delta) > PULSES.stuck_move
            and final is not None
            and abs(final - start) <= PULSES.stuck_move
            and await self.drive.is_stuck()
        ):
            raise MotorError(f"{NAME} did not move and is stuck mid-move ({await self.drive.diag()})")
        return PercentMove(start=start, target=target, final=final, settled=settled)

    async def open_to(self, percent: float) -> PercentMove | None:
        """move_to_percent for an opening; `percent` 0 (fully open) is open_fully()'s crash
        instead, which stops itself at the open stop, and returns None. An open that stops
        short is handled by _finish_open."""
        if percent <= 0:
            await self.open_fully()
            return None
        move = await self.move_to_percent(percent)
        await self._finish_open(move)
        return move

    async def _finish_open(self, move: PercentMove) -> None:
        """After an opening `move`: one that stopped short is still pushing on a stop, which
        ends in a stuck run or a position-deviation alarm, so release the push (an open holds
        nothing), then refuse with GRIPPER_ALARM if the drive alarmed anyway, rather than
        leave every later command silently ignored."""
        if move.final is None or abs(move.final - move.target) <= PULSES.short_open:
            return
        LOG.warning(
            "%s open stopped short (%s of %s); releasing the push", NAME, move.final, move.target
        )
        await self.drive.release_push()
        await self._require_no_alarm()

    def mm_to_percent(self, mm: float) -> float:
        """Convert a gap of `mm` between the jaws to a percent of the measured stroke (0 open,
        100 closed): CLOSED_GAP_MM is 100 and MAX_OPEN_MM is 0, linear in between, clamped to
        0-100. Needs home(), whose stroke the percent is a share of."""
        if self.open_range is None or self.open_sign is None:
            raise MovementError(f"{NAME} is not homed")
        return max(0.0, min(100.0, 100.0 * (1.0 - (mm - CLOSED_GAP_MM) / STROKE_MM)))

    def calc_open_pos(self, tube_diameter_mm: float) -> float:
        """The percent to open to before gripping a tube `tube_diameter_mm` wide: the tube's
        width plus OPEN_TOLERANCE mm, so the jaws pass over it. 0 (fully open, a crash in
        open_to) when that is wider than the jaws open."""
        return self.mm_to_percent(tube_diameter_mm + OPEN_TOLERANCE)

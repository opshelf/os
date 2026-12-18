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
from hardware.motors.ic42_drive import DRIVE, IC42Drive

from openshelf_os.cherry_picker.models import (
    CherryPickerMotorName,
    GripperPulses,
    JawDirection,
    PercentMove,
    TubeGripperConfig,
    ZeroRef,
)
from openshelf_os.exceptions import MovementError

LOG = logging.getLogger(__name__)

NAME = CherryPickerMotorName.TUBE_GRIPPER
CRASH_TIMEOUT_S = 8.0
PULSES = GripperPulses()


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
        senses the tube; a percent move would only drive to a position."""
        await self.crash_close(force_pct)
        _final, settled = await self.drive.wait_until_settled(CRASH_TIMEOUT_S)
        if not settled:
            raise MotorTimeoutError(f"{NAME} grip never stalled ({await self.drive.diag()})")
        self.zero_ref = ZeroRef.CLOSED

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

    async def open_to(self, percent: float) -> PercentMove:
        """move_to_percent for an opening. The measured open peak can be out of reach of a
        normal move; an open that stops short is still pushing, which ends in a stuck run or
        a position-deviation alarm, so release the push (an open holds nothing)."""
        move = await self.move_to_percent(percent)
        if move.final is not None and abs(move.final - move.target) > PULSES.short_open:
            LOG.warning(
                "%s open stopped short (%s of %s); releasing the push", NAME, move.final, move.target
            )
            await self.drive.release_push()
        return move

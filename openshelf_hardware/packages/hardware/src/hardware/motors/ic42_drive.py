"""Modbus driver for the IC42ET05-family integrated steppers (the cherry picker's tube
gripper and revolute).

Ported from cherrypicker_app.py; the register meanings come from that script and its hardware
notes, not from the drive manual. These drives share the RS-485 bus with the gantry axes, so
every poll here is a bounded single transaction: a silent drive must not hold the bus, and
pymodbus closes the shared connection after a run of unanswered requests.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from enum import IntEnum, IntFlag

from hardware.controller import SharedModbusController
from hardware.exceptions import ModbusError, MotorError
from hardware.motors import motion_start

LOG = logging.getLogger(__name__)


class Register(IntEnum):
    """Holding register addresses. INT32 registers span two, low word first."""

    POSITION = 0x0004  # INT32, encoder counts
    STATUS = 0x0006  # 2 registers, see StatusBit and RunState
    CURRENT_MA = 0x001A
    SOFT_NEG_LIMIT = 0x006E  # INT32
    SOFT_POS_LIMIT = 0x0070  # INT32
    TORQUE_MODE = 0x009E  # bits 15-8 mode, bits 7-0 torque level (0-230)
    ALARM = 0x00A3  # low nibble is the current Alarm. Never write 0x00A4: it rotates the history.
    RUN_STOP = 0x00CB  # see RunCommand and collision_home_command
    ABS_MOVE_TRIGGER = 0x00D0  # INT32: writing it starts an absolute move
    ENABLE = 0x00D4  # see Enable
    TARGET_SPEED = 0x00D8  # INT32, rpm x 100
    REL_MOVE = 0x00DE  # INT32: writing it starts a relative move
    ABS_MOVE = 0x00E8  # INT32: writing it starts an absolute move


class Enable(IntEnum):
    """Values for Register.ENABLE."""

    HOLD = 0x0000  # hold torque
    RELEASE = 0x0001  # release the windings so the drive turns by hand
    RESTART = 0x0100  # restart the driver; it reboots without replying


class RunCommand(IntEnum):
    """Values for Register.RUN_STOP, besides collision_home_command words."""

    STOP = 0x8000


class RunState(IntEnum):
    """The run state in bits 8-9 of Register.STATUS."""

    IDLE = 0
    ABOUT_TO_RUN = 1
    RUNNING = 3


class StatusBit(IntFlag):
    """Flags in the 32-bit Register.STATUS value."""

    POS_ERROR_WARN = 1 << 10  # position error over its threshold
    IN_POSITION = 1 << 12
    SOFT_NEG_LIMIT = 1 << 13
    SOFT_POS_LIMIT = 1 << 14
    AT_ORIGIN = 1 << 15
    ENABLED = 1 << 16
    POS_ERROR_POSITIVE = 1 << 20  # the position error's sign, not a warning


class Alarm(IntEnum):
    """Alarm codes in the low nibble of Register.ALARM."""

    NORMAL = 0
    PHASE_OVERCURRENT = 1
    SUPPLY_OVERVOLTAGE = 2
    SUPPLY_UNDERVOLTAGE = 3
    PHASE_A_OPEN = 4
    PHASE_B_OPEN = 5
    POSITION_DEVIATION = 6  # also reported for any other alarm
    INTERNAL_24V_OFFSET = 7
    AI_VOLTAGE = 8
    BI_VOLTAGE = 9
    ENCODER = 10


@dataclass(frozen=True)
class DriveConstants:
    """Fixed values for collision-home runs and the soft position limit."""

    torque_mode_collision_home: int = 0x01
    max_torque_level: int = 230
    mode_settle_s: float = 0.02  # between the mode write and the run command; needed on hardware
    soft_pos_limit_open: int = 2_147_483_647  # the factory default: no positive limit


@dataclass(frozen=True)
class PollSettings:
    """Timing of position polls, and of the wait for a restarted driver to answer."""

    interval_s: float = 0.05
    timeout_s: float = 1.0  # response timeout of one bounded read
    # A poll loop gives up after this many unanswered reads in a row. pymodbus closes the shared
    # connection after retries + 4 (7 here) consecutive unanswered requests.
    max_missed: int = 3
    settle_reads: int = 3  # equal reads in a row that count as settled
    restart_hold_s: float = 0.5  # frames to a restarted driver are held back this long
    restart_wait_s: float = 5.0
    # One poll a second while the driver reboots keeps the unanswered requests under that limit.
    restart_interval_s: float = 1.0
    restart_timeout_s: float = 0.3


DRIVE = DriveConstants()
POLL = PollSettings()


def describe(value: int, kind: type[IntEnum]) -> str:
    """The member name of `value` in `kind` (Alarm or RunState), or the number if unknown."""
    try:
        return kind(value).name
    except ValueError:
        return str(value)


def to_int32(low: int, high: int) -> int:
    """Signed INT32 from two registers, low word first (this drive's order)."""
    value = (int(low) & 0xFFFF) | ((int(high) & 0xFFFF) << 16)
    return value - 0x1_0000_0000 if value >= 0x8000_0000 else value


def split_int32(value: int) -> list[int]:
    """Two registers, low word first, for a signed INT32."""
    unsigned = int(value) & 0xFFFF_FFFF
    return [unsigned & 0xFFFF, unsigned >> 16]


def collision_home_command(direction: int, offset_pulses: int) -> int:
    """Run/stop word for a collision-home run: drive in `direction` (0 or 1) until it stalls,
    back off `offset_pulses`, and make that position 0."""
    offset = max(0, min(0x3FFF, int(offset_pulses)))
    return ((direction & 1) << 15) | (offset << 1) | 0x0001


class IC42Drive:
    """One IC42 drive: register access, motion commands, alarm handling and settle polling.

    Not safe for concurrent commands to the same drive: the caller serializes motion.
    """

    def __init__(
        self,
        controller: SharedModbusController,
        motor_id: int,
        name: str,
        on_reference_lost: Callable[[bool], None] | None = None,
    ) -> None:
        """`name` identifies the drive in logs and in the motion start slot.
        `on_reference_lost(restart)` is called when a driver restart (restart=True) or a
        release (restart=False) leaves the position reference unknown."""
        self.controller = controller
        self.motor_id = int(motor_id)
        self.name = name
        self._on_reference_lost = on_reference_lost or (lambda _restart: None)

    # Register access

    async def _read(
        self, address: int, count: int, *, bounded: bool = False, timeout_s: float | None = None
    ) -> tuple[int, ...]:
        """Read `count` registers. `bounded` makes it one transaction with no retry, timing
        out after `timeout_s` (default POLL.timeout_s); otherwise the controller's retries."""
        if bounded:
            return await self.controller.read_holding_register_block(
                self.motor_id,
                address,
                count,
                attempts=1,
                modbus_retries=0,
                modbus_timeout_s=POLL.timeout_s if timeout_s is None else timeout_s,
            )
        return await self.controller.read_holding_register_block(self.motor_id, address, count)

    async def read_int32(self, address: int, *, bounded: bool = False) -> int:
        """Read a signed INT32 register pair."""
        low, high = await self._read(address, 2, bounded=bounded)
        return to_int32(low, high)

    async def write(self, address: int, value: int) -> None:
        """Write one 16-bit register (retried: only for writes that are safe to repeat)."""
        await self.controller.write_single_register(self.motor_id, address, int(value) & 0xFFFF)

    async def write_int32(self, address: int, value: int, *, once: bool = False) -> None:
        """Write an INT32. `once` sends it a single time with no retry, for a write that
        starts a relative move: a retried copy would move the drive again."""
        if once:
            await self.controller.write_register_block(
                self.motor_id, address, split_int32(value), attempts=1, modbus_retries=0
            )
        else:
            await self.controller.write_register_block(self.motor_id, address, split_int32(value))

    async def _start(self, address: int, value: int, *, once: bool = False) -> None:
        """Write a register that starts motion, in the shared start slot."""
        async with motion_start.start_slot(self.name):
            await self.write_int32(address, value, once=once)

    # State

    async def read_position(self, *, bounded: bool = False) -> int:
        """Encoder position in counts."""
        return await self.read_int32(Register.POSITION, bounded=bounded)

    async def read_status(self, *, bounded: bool = False) -> int:
        """The 32-bit status value: StatusBit flags and the run state."""
        low, high = await self._read(Register.STATUS, 2, bounded=bounded)
        return (int(low) & 0xFFFF) | ((int(high) & 0xFFFF) << 16)

    async def run_state(self, *, bounded: bool = False) -> int:
        """The run state (a RunState value; other values are possible)."""
        return (await self.read_status(bounded=bounded) >> 8) & 0x3

    async def alarm_code(self, *, bounded: bool = False, timeout_s: float | None = None) -> int:
        """The current alarm (an Alarm value; Alarm.NORMAL is none)."""
        (value,) = await self._read(Register.ALARM, 1, bounded=bounded, timeout_s=timeout_s)
        return int(value) & 0x0F

    async def read_current_ma(self) -> int:
        """Motor current in mA, as a bounded read."""
        (value,) = await self._read(Register.CURRENT_MA, 1, bounded=True)
        return int(value)

    async def diag(self) -> str:
        """Alarm, status bits, position, current and soft limits, for logs. Read-only; a
        failed read is reported in the text rather than raised."""
        parts: list[str] = []
        try:
            parts.append(f"alarm={describe(await self.alarm_code(bounded=True), Alarm)}")
        except ModbusError:
            parts.append("alarm read failed")
        try:
            status = await self.read_status(bounded=True)
            parts += [
                f"run={describe((status >> 8) & 0x3, RunState)}",
                f"enabled={int(bool(status & StatusBit.ENABLED))}",
                f"pos_err_warn={int(bool(status & StatusBit.POS_ERROR_WARN))}",
                f"pos_err_dir={'+' if status & StatusBit.POS_ERROR_POSITIVE else '-'}",
                f"at_origin={int(bool(status & StatusBit.AT_ORIGIN))}",
                f"soft_neg_limit={int(bool(status & StatusBit.SOFT_NEG_LIMIT))}",
                f"soft_pos_limit={int(bool(status & StatusBit.SOFT_POS_LIMIT))}",
                f"in_position={int(bool(status & StatusBit.IN_POSITION))}",
            ]
        except ModbusError:
            parts.append("status read failed")
        for label, read in (
            ("pos", self.read_position(bounded=True)),
            ("current_mA", self.read_current_ma()),
            ("soft_neg_limit_val", self.read_int32(Register.SOFT_NEG_LIMIT, bounded=True)),
            ("soft_pos_limit_val", self.read_int32(Register.SOFT_POS_LIMIT, bounded=True)),
        ):
            try:
                parts.append(f"{label}={await read}")
            except ModbusError:
                parts.append(f"{label} read failed")
        return ", ".join(parts)

    # Motion

    async def move_absolute(self, target: int, rpm: float) -> None:
        """Start an absolute move to `target` counts at `rpm`. Returns once it is accepted."""
        await self.write(Register.ENABLE, Enable.HOLD)
        await self.write_int32(Register.TARGET_SPEED, int(rpm * 100))
        await self._start(Register.ABS_MOVE, int(target))

    async def move_relative(self, delta: int, rpm: float) -> None:
        """Start a relative move of `delta` counts at `rpm`. Returns once it is accepted.

        The move write is sent once: if its reply is lost it raises, and the move may still
        have started.
        """
        await self.write(Register.ENABLE, Enable.HOLD)
        # The driver ignores a run when both position and 0x00D0 are 0, so write 0x00D0 first.
        # It starts an absolute move itself: write the current position so that move is empty.
        # A failed read raises here; guessing a value would be a real move.
        position = await self.read_position()
        await self.write_int32(Register.ABS_MOVE_TRIGGER, position if position else 1)
        await self.write_int32(Register.TARGET_SPEED, int(rpm * 100))
        await self._start(Register.REL_MOVE, int(delta), once=True)

    async def collision_home(self, direction: int, offset_pulses: int, torque_level: int) -> None:
        """Start a collision-home run (see collision_home_command) limited to `torque_level`
        (0-230). Returns once it is accepted, not when the drive stalls."""
        level = max(0, min(DRIVE.max_torque_level, int(torque_level)))
        await self.write(Register.ENABLE, Enable.HOLD)
        await self.write(Register.TORQUE_MODE, (DRIVE.torque_mode_collision_home << 8) | level)
        await asyncio.sleep(DRIVE.mode_settle_s)
        async with motion_start.start_slot(self.name):
            await self.write(Register.RUN_STOP, collision_home_command(direction, offset_pulses))

    async def clear_soft_pos_limit(self) -> None:
        """Set the positive soft limit back to its factory default and read it back. A stray
        tight value (seen: 5) silently clamps position moves; collision-home runs ignore it."""
        await self.write_int32(Register.SOFT_POS_LIMIT, DRIVE.soft_pos_limit_open)
        value = await self.read_int32(Register.SOFT_POS_LIMIT)
        if value != DRIVE.soft_pos_limit_open:
            raise MotorError(f"{self.name} soft position limit did not take (read back {value})")

    async def cut_torque(self) -> None:
        """Release torque and take it back at once: ends a move without a stop command."""
        await self.write(Register.ENABLE, Enable.RELEASE)
        await self.write(Register.ENABLE, Enable.HOLD)

    # Enable, stop, restart

    async def stop(self) -> None:
        """Send the run/stop command. Unverified on hardware outside collision-home runs."""
        await self.write(Register.RUN_STOP, RunCommand.STOP)

    async def set_enabled(self, enabled: bool) -> None:
        """Hold torque, or release the windings so the drive can be turned by hand. Stops any
        run first when releasing, so it does not resume when torque comes back."""
        if not enabled:
            await self.stop()
        await self.write(Register.ENABLE, Enable.HOLD if enabled else Enable.RELEASE)

    async def restart_driver(self) -> bool:
        """Restart the driver (as a power cycle would), which clears a latched alarm such as a
        position deviation. Sent once: the driver reboots without replying. Waits for it to
        answer, restores holding torque and returns whether the alarm cleared.

        A restart can reset the encoder count, so any position reference is dropped.
        """
        await self.controller.send_without_reply(
            self.motor_id, Register.ENABLE, Enable.RESTART, busy_after_s=POLL.restart_hold_s
        )
        self._on_reference_lost(True)
        started = time.monotonic()
        code: int | None = None
        while True:
            try:
                code = await self.alarm_code(bounded=True, timeout_s=POLL.restart_timeout_s)
                break
            except ModbusError:
                if time.monotonic() - started + POLL.restart_interval_s > POLL.restart_wait_s:
                    break
                await asyncio.sleep(POLL.restart_interval_s)
        if code is None:
            LOG.warning(
                "%s did not answer within %.0f s of a driver restart", self.name, POLL.restart_wait_s
            )
            return False
        await self.write(Register.ENABLE, Enable.HOLD)
        LOG.info(
            "%s driver restarted after %.1f s, alarm: %s",
            self.name, time.monotonic() - started, describe(code, Alarm),
        )
        return code == Alarm.NORMAL

    async def reset_if_alarmed(self) -> None:
        """Restart the driver if an alarm is latched. Raises MotorError if the drive does not
        answer or the restart does not clear the alarm."""
        try:
            code = await self.alarm_code(bounded=True)
        except ModbusError as exc:
            raise MotorError(f"{self.name} is not responding; check its power and wiring") from exc
        if code == Alarm.NORMAL:
            return
        LOG.warning("%s alarm: %s; restarting its driver", self.name, describe(code, Alarm))
        if not await self.restart_driver():
            raise MotorError(f"{self.name} driver restart did not clear its alarm; power-cycle it")

    # Stuck moves

    async def is_stuck(self) -> bool:
        """Whether the driver still reports running although position has stopped: a move
        blocked partway, pushing against something. In that state the driver ignores new
        move and collision-home commands. Only meaningful once motion should have ended."""
        first = await self.read_position(bounded=True)
        if await self.run_state(bounded=True) != RunState.RUNNING:
            return False
        await asyncio.sleep(0.15)
        return (
            await self.read_position(bounded=True) == first
            and await self.run_state(bounded=True) == RunState.RUNNING
        )

    async def release_push(self) -> None:
        """Cancel whatever the driver is still trying to do (stop, release torque, hold torque
        again), then wait for it to report idle so the next command is not ignored. Drops
        anything a gripper holds, and the position reference."""
        await self.set_enabled(False)
        await asyncio.sleep(0.1)
        await self.set_enabled(True)
        self._on_reference_lost(False)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                if await self.run_state(bounded=True) == RunState.IDLE:
                    break
            except ModbusError:
                break
            await asyncio.sleep(POLL.interval_s)
        await asyncio.sleep(0.3)
        try:
            idle = await self.run_state(bounded=True) == RunState.IDLE
        except ModbusError:
            idle = True
        if not idle:
            LOG.warning("%s still not idle after release (%s)", self.name, await self.diag())

    async def clear_stuck_move(self) -> bool:
        """release_push if the drive is stuck mid-move. Returns whether it was."""
        if not await self.is_stuck():
            return False
        LOG.warning("%s stuck mid-move (%s); stopping and re-enabling it", self.name, await self.diag())
        await self.release_push()
        return True

    # Polling

    async def poll_positions(self, timeout_s: float) -> AsyncIterator[tuple[float, int]]:
        """Yield (elapsed_s, position) every POLL.interval_s until `timeout_s`. An unanswered
        read is skipped; POLL.max_missed in a row raise ModbusError."""
        started = time.monotonic()
        missed = 0
        while time.monotonic() - started < timeout_s:
            await asyncio.sleep(POLL.interval_s)
            try:
                position = await self.read_position(bounded=True)
            except ModbusError:
                missed += 1
                if missed >= POLL.max_missed:
                    raise
                continue
            missed = 0
            yield time.monotonic() - started, position

    async def wait_until_settled(self, timeout_s: float) -> tuple[int | None, bool]:
        """Poll position until POLL.settle_reads equal reads in a row, or `timeout_s`. Returns
        the last position read and whether it settled."""
        last: int | None = None
        stable = 0
        async for _elapsed, position in self.poll_positions(timeout_s):
            stable = stable + 1 if position == last else 0
            last = position
            if stable >= POLL.settle_reads:
                return last, True
        return last, False

    async def observe_peak(self, timeout_s: float) -> tuple[int, int]:
        """Watch a running motion until it settles or `timeout_s`, without intervening.
        Returns (largest |position| seen, that position with its sign)."""
        peak = 0
        peak_signed = 0
        last: int | None = None
        stable = 0
        async for _elapsed, position in self.poll_positions(timeout_s):
            if abs(position) > peak:
                peak, peak_signed = abs(position), position
            stable = stable + 1 if position == last else 0
            last = position
            if stable >= POLL.settle_reads:
                break
        return peak, peak_signed

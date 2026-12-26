import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum

from hardware.controller import SharedModbusController, port_priority
from hardware.exceptions import MotorError, MotorTimeoutError
from hardware.motors import motion_log, motion_start

logger = logging.getLogger(__name__)


# Fault bit 2 is comm-loss (>1 s idle bus); the manual says it does not affect motion.
FAULT_COMM_LOSS = 1 << 2
# A new command can report the previous move's gOBJ until the drive picks it up.
STALE_OBJ_WINDOW_S = 0.15
# Splayed against a tray or container wall the fingers stop 8-13 counts short of the open target
# (lb4a-3, 2026-10-19). The drive also reports INNER with the fingers 80+ counts short, caught on a
# lip or the floor of the opening with nothing held, so a contact further out than this is no grip.
GRIP_POSITION_MARGIN = 0x30
# Preset 2 (release) target. Fingers that bottom out on their own end stop a few counts short of it
# stall at the force limit and the drive reports a closing contact (lb4a-5, 2026-11-03: OUTER at
# 0xFA-0xFC, current 0x7F-0x83, against a clean 0xFD/NONE release), so a contact that close to the
# retracted end holds nothing.
RELEASE_POSITION = 0xFE
RETRACTED_MARGIN = 0x10
# Preset 1 (open/grip) force, 0x01..0xFF. 0x30 (~19%) held 5 kg with zero slip and steady current
# on lb4a-3 (2026-12-02) while cutting finger-bolt prying load by 62% vs 0x80. Release stays higher
# so retracted fingers never stick.
DEFAULT_GRIP_FORCE = 0x30
DEFAULT_RELEASE_FORCE = 0x80
# Control reg held at 0 before the 1 write; the hand re-activation that fixed lb4a-9 (2026-12-12) used 1 s.
DEACTIVATE_HOLD_S = 1.0
# Control register stops (Homwing manual 6.2.1): rACT=0 stops an activation and leaves the drive
# unactivated; clearing rGTO alone stops a preset move and keeps the activation.
STOP_ACTIVATION = 0x0000
STOP_MOVE = 0x0003


class GripObject(IntEnum):
    """gOBJ (status bits 6-7)."""

    MOVING = 0
    INNER = 1
    OUTER = 2
    NONE = 3


@dataclass(frozen=True)
class GripState:
    """Decoded 0x07D0-0x07D2: status, fault, position (gPR), current (gCU)."""

    status: int
    fault: int
    position: int
    current: int
    open_position: int | None = None

    @property
    def obj(self) -> GripObject:
        return GripObject((self.status >> 6) & 0x3)

    @property
    def dropped(self) -> bool:
        return bool(self.status & 0x2)

    @property
    def activated(self) -> bool:
        """gSTA activation bit; until set (e.g. after a power loss) gOBJ means nothing."""
        return bool(self.status & (1 << 5))

    @property
    def holding(self) -> bool:
        """Any finger contact. Unlike gripped, a contact past the grip margin still ties the tool
        to whatever the fingers touch, so motion would drag it. A stall at the retracted end of travel
        is not contact with anything."""
        if self.obj not in (GripObject.INNER, GripObject.OUTER):
            return False
        return self.position < RELEASE_POSITION - RETRACTED_MARGIN

    @property
    def gripped(self) -> bool:
        """Contact within the grip window. The drop flag does not count against it: a tray first
        caught narrow on one window edge squares up and the fingers move on to the cell's normal
        width with drop=1 while still holding it (lb4a-9 B:3:0, B:6:0, 2026-12-13)."""
        if self.obj not in (GripObject.INNER, GripObject.OUTER):
            return False
        return (
            self.open_position is None
            or self.position <= self.open_position + GRIP_POSITION_MARGIN
        )

    @property
    def reseated(self) -> bool:
        """Gripped although the drive raised drop: the fingers moved on after first contact."""
        return self.dropped and self.gripped

    def __str__(self) -> str:
        return (
            f"obj={self.obj.name} drop={int(self.dropped)} pos=0x{self.position:02X} "
            f"cu=0x{self.current:02X} fault=0x{self.fault:02X}"
        )


@dataclass
class FingerTrace:
    """Every state wait_for_servo polled for one finger command, as (t_ms since the command
    write, gOBJ, position, current, drop)."""

    command: str
    written_at: float
    samples: list[tuple[int, int, int, int, int]] = field(default_factory=list)
    # Returned without ever seeing MOVING: gOBJ may still be the previous command's.
    stale_exit: bool = False
    state: GripState | None = None


class Servo:
    last_trace: FingerTrace | None = None
    activation_count = 0
    activated_at: float | None = None

    def __init__(self, controller: SharedModbusController, params: dict | None = None):
        if params is None:
            params = {}

        self._motor_id = int(params.get("motor_id", 0x9))
        self._controller = controller
        self._control_reg = int(params.get("control_reg", 0x3E8))
        self._status_reg = int(params.get("status_reg", 0x07D0))
        self._open_position = int(params.get("open_position", 0x20)) & 0xFF
        grip_force = int(params.get("grip_force", DEFAULT_GRIP_FORCE))
        if not 0x01 <= grip_force <= 0xFF:
            raise ValueError(f"grip_force 0x{grip_force:02X} outside 0x01..0xFF")
        self._grip_force = grip_force
        self._configured = False
        # An activation since the last full configure() ran with the tool's contents unknown, so the
        # travel it learned is suspect until configure() re-teaches it with the tool known empty.
        self.reteach_owed = False
        # Activation was withheld because a tray may be on the tool; only a full configure() clears it.
        self.activation_deferred = False
        # A safety input held back or cut short the activation of a tool known empty. Until a full
        # configure() clears it, an unactivated drive is no sign of a tray and no pick may run.
        self.activation_held = False
        # Called when holding turns True, before the fingers move, so the fact can be made durable.
        self.on_hold: Callable[[], None] | None = None
        # Last grip command: True from an open() (fingers may hold a tray) until a completed
        # close(); None until either runs. Stands in for gOBJ when that cannot be read.
        self.holding = None
        self._on_init_progress: Callable[[str, str, str | None], None] | None = None
        # Called at the top of every finger command (open, safe_open, close), before it moves.
        self.on_command: Callable[[], None] | None = None

    @property
    def holding(self) -> bool | None:
        return getattr(self, "_holding", None)

    @holding.setter
    def holding(self, value: bool | None) -> None:
        on_hold = getattr(self, "on_hold", None)
        if value is True and self.holding is not True and on_hold is not None:
            on_hold()
        self._holding = value

    def _emit_init(
        self,
        phase: str,
        detail: str = "",
        reason: str | None = None,
        code: str | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        reporter = getattr(self, "_on_init_progress", None)
        if reporter is None:
            return
        try:
            reporter(phase, detail, reason, code, params)
        except Exception:
            pass

    async def configure(
        self, reason: str = "startup", *, reactivate: bool = True
    ) -> None:
        """Re-teach the finger travel: deactivate, activate (a ~3 s full stroke), then write the
        presets and retract. Activation learns the travel from wherever the fingers can go, so a
        tray in them teaches a wrong one (lb4a-9, 2026-12-12): call this only with an empty tool
        out in free air. reactivate=False writes only the presets to an activated drive; an
        unactivated one cannot move its fingers at all, so it still activates, owing a re-teach."""
        try:
            self._emit_init("configuring")
            state = await self.read_state()
            if (
                reactivate is True
                or state.activated is False
                or state.fault & ~FAULT_COMM_LOSS
            ):
                state = await self._activate(reason, state)
                self.reteach_owed = reactivate is False
                if reactivate is True:
                    self.activation_deferred = False
                    self.activation_held = False

            await self._controller.write_single_register(
                self._motor_id,
                0x03EB,
                0x8000 | self._open_position,
            )

            await self._controller.write_single_register(
                self._motor_id,
                0x03ED,
                0x8000 | RELEASE_POSITION,
            )

            await self._controller.write_single_register(
                self._motor_id,
                0x03EF,
                0x80C0,
            )

            await self._controller.write_single_register(
                self._motor_id, 0x03EC, self._grip_force
            )
            await self._controller.write_single_register(
                self._motor_id, 0x03EE, DEFAULT_RELEASE_FORCE
            )
            await self._controller.write_single_register(
                self._motor_id, 0x03F0, DEFAULT_RELEASE_FORCE
            )
            self._configured = True

            if state.position < RELEASE_POSITION - RETRACTED_MARGIN:
                try:
                    await self.close()
                except asyncio.CancelledError:
                    await self._stop_fingers(STOP_MOVE)
                    raise

            self._emit_init("ready")
        except asyncio.CancelledError:
            # Whichever step the cancel cut short (the activation stroke, the preset writes or the
            # retract), the drive may be unactivated or the fingers part way out: owe the configure.
            # Only a tool known empty makes it a safety hold; with the contents unknown or a tray
            # possible, a hold would let may_hold_tray count the unreadable gripper as empty.
            self.hold_activation(held=reactivate is True or self.holding is False)
            raise
        except Exception as e:
            self._emit_init("failed", detail="configure", code="servo_config_failed")
            raise MotorError(f"Failed to configure servo: {e!s}") from e

    def hold_activation(self, held: bool = True) -> None:
        """Owe a full configure() to a tool known empty; its fingers stay where they are. held=False
        owes it without the safety hold, for a drive cut short while a tray may be on the tool."""
        self._configured = False
        self.reteach_owed = True
        if held is True:
            self.activation_held = True
        self._emit_init("pending")

    async def _stop_fingers(self, command: int) -> None:
        """Cancelling a finger motion only stops the polling: the drive finishes it by itself."""
        # A safety stop goes ahead of the reads and writes queued on the shared port.
        priority = port_priority.set(True)
        try:
            await self._controller.write_single_register(
                self._motor_id, self._control_reg, command
            )
        except Exception as e:
            logger.warning("gripper stop failed; the fingers may finish: %s", e, exc_info=e)
        finally:
            port_priority.reset(priority)

    async def _activate(self, reason: str, before: GripState) -> GripState:
        # An activated drive keeps its activation bit until the 0 write lands; without the hold the
        # 1 write can find it still set and wait_for_activate returns before any stroke.
        await self._controller.write_single_register(
            self._motor_id, self._control_reg, 0x0
        )
        await asyncio.sleep(DEACTIVATE_HOLD_S)
        # Activation strokes the fingers to learn their travel: a motion start.
        try:
            async with motion_start.start_slot("gripper"):
                await self._controller.write_single_register(
                    self._motor_id, self._control_reg, 0x1
                )
            await self.wait_for_activate()
        except asyncio.CancelledError:
            await self._stop_fingers(STOP_ACTIVATION)
            raise
        # Finger positions are relative to the travel each activation learns.
        self.activation_count += 1
        self.activated_at = time.monotonic()
        after = await self.read_state()
        logger.info(
            "gripper activated (%s): before %s act=%d, after %s act=%d",
            reason,
            before,
            int(before.activated),
            after,
            int(after.activated),
        )
        return after

    @property
    def open_position(self) -> int:
        return self._open_position

    @property
    def grip_force(self) -> int:
        return self._grip_force

    async def set_open_position(self, value: int) -> None:
        """Change the preset 1 target on the running drive; configure() wrote it the same way."""
        if not 0x00 <= value < 0xC0:
            raise ValueError(f"open_position 0x{value:02X} outside 0x00..0xBF")
        await self._ensure_configured()
        await self._controller.write_single_register(
            self._motor_id, 0x03EB, 0x8000 | value
        )
        self._open_position = value

    async def set_grip_force(self, value: int) -> None:
        """Change the preset 1 force on the running drive; configure() wrote it the same way."""
        if not 0x01 <= value <= 0xFF:
            raise ValueError(f"grip_force 0x{value:02X} outside 0x01..0xFF")
        await self._ensure_configured()
        await self._controller.write_single_register(self._motor_id, 0x03EC, value)
        self._grip_force = value

    async def wait_for_activate(self):
        start_time = time.monotonic()

        while True:
            status = await self._controller.read_holding_registers(
                self._motor_id, self._status_reg
            )

            if status is None:
                raise MotorError("Failed to read motor status during activation")

            activation_status = status & (1 << 5)

            if activation_status:
                return

            if time.monotonic() - start_time > 6:
                raise MotorTimeoutError("Motor activation timed out after 6 seconds")

            await asyncio.sleep(0.01)

    async def read_state(self) -> GripState:
        """Read status, fault, position and current in one transaction."""
        r = await self._controller.read_holding_register_block(
            self._motor_id, self._status_reg, 3
        )
        return self._decode_state(r)

    async def read_state_bounded(self, timeout_s: float) -> GripState:
        """read_state as one transaction with no retries, failing within timeout_s, so a silent
        gripper cannot hold the shared port lock through the client's retry loop."""
        r = await self._controller.read_holding_register_block(
            self._motor_id,
            self._status_reg,
            3,
            attempts=1,
            modbus_retries=0,
            modbus_timeout_s=timeout_s,
        )
        return self._decode_state(r)

    def _decode_state(self, r: tuple[int, ...]) -> GripState:
        return GripState(
            r[0] & 0xFF,
            r[1] & 0xFF,
            (r[1] >> 8) & 0xFF,
            (r[2] >> 8) & 0xFF,
            self._open_position,
        )

    def _notify_command(self) -> None:
        if self.on_command is not None:
            self.on_command()

    async def wait_for_servo(
        self, timeout: float = 5.0, trace: FingerTrace | None = None
    ) -> GripState:
        """Poll until gOBJ reports a result; raise on drive faults."""
        start_time = time.monotonic()
        seen_moving = False

        while True:
            state = await self.read_state()
            if trace is not None:
                trace.samples.append(
                    (
                        round((time.monotonic() - trace.written_at) * 1000),
                        int(state.obj),
                        state.position,
                        state.current,
                        int(state.dropped),
                    )
                )

            if state.fault & ~FAULT_COMM_LOSS:
                raise MotorError(f"Gripper fault: {state}")

            if state.obj is GripObject.MOVING:
                seen_moving = True
            elif seen_moving or time.monotonic() - start_time > STALE_OBJ_WINDOW_S:
                if trace is not None:
                    trace.stale_exit = not seen_moving
                    trace.state = state
                return state

            if time.monotonic() - start_time > timeout:
                raise MotorTimeoutError(
                    f"Servo motion timed out after {timeout} seconds"
                )

            await asyncio.sleep(0.01)

    def _start_trace(self, command: str) -> FingerTrace | None:
        if motion_log.ENABLED is False:
            return None
        self.last_trace = FingerTrace(command, time.monotonic())
        return self.last_trace

    async def _ensure_configured(self) -> None:
        # The fingers may hold a tray here.
        if self._configured is False:
            await self.configure("finger command", reactivate=False)

    async def open(self) -> GripState:
        """Preset 1: splay fingers (inner-support grip)."""
        self._notify_command()
        await self._ensure_configured()
        self.holding = True
        try:
            async with motion_start.start_slot("gripper"):
                await self._controller.write_single_register(
                    self._motor_id, self._control_reg, 0x080B
                )
            return await self.wait_for_servo(trace=self._start_trace("open"))
        except Exception as e:
            raise MotorError(f"Failed to open servo: {e!s}") from e

    async def safe_open(self) -> GripState:
        self._notify_command()
        await self._ensure_configured()
        try:
            async with motion_start.start_slot("gripper"):
                await self._controller.write_single_register(
                    self._motor_id, self._control_reg, 0x0A0B
                )
            return await self.wait_for_servo(trace=self._start_trace("safe_open"))
        except Exception as e:
            raise MotorError(f"Failed to safe-open servo: {e!s}") from e

    async def close(self) -> GripState:
        """Preset 2: retract fingers (release)."""
        self._notify_command()
        await self._ensure_configured()
        async with motion_start.start_slot("gripper"):
            await self._controller.write_single_register(
                self._motor_id, self._control_reg, 0x090B
            )
        state = await self.wait_for_servo(trace=self._start_trace("close"))
        self.holding = False
        return state

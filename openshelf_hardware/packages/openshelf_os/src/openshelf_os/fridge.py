from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import AsyncIterator, Awaitable, Callable, Literal, Optional

from hardware.controller import SharedModbusController as Controller
from hardware.motor import Motor
from openshelf_os.config.settings import DemoFridgeSettings
from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import (
    ConfigError,
    FridgeSafetyError,
    MotorError,
    RotationClearanceError,
)
from openshelf_os.storage import StorageModuleCellLocation, StorageModuleSide

FRIDGE_HOME_LIMIT_PIN = "fridge_lim_min"

DoorDirection = Literal["left", "right"]
# Half widths of the door leaf (LB5 fridge cabinet CAD) and of the toolhead body (LB4a CAD).
DOOR_HALF_WIDTH_MM = 390.0
TOOL_HALF_WIDTH_MM = 110.0
TOOL_DOOR_CLEARANCE_MM = 10.0
# An open door may stop this far short of clearing its half of the fridge.
DOOR_MAX_SHORT_OF_CENTRE_MM = 25.0
# How far past the open door's edge the tool's X must be to turn: its back swings through the door
# plane. Free turns measured on lb5-1 (2026-12-31) at X 296 (door right) and X 566 (door left);
# nearer the middle is untested.
TURN_EDGE_CLEARANCE_MM: dict[DoorDirection, float] = {"right": 225.0, "left": 145.0}
TURN_X_TOLERANCE_MM = 1.0


class FridgeDoorSession:
    """The door while a calibration works in the fridge; it moves only to change sides."""

    def __init__(self, fridge: DemoFridge) -> None:
        self._fridge = fridge
        self._direction: DoorDirection | None = None

    async def open(self, direction: DoorDirection) -> None:
        if direction == self._direction:
            return
        self._direction = None
        await self._fridge.open_door(direction)
        self._direction = direction

    async def open_for_x(self, x_mm: float) -> None:
        await self.open(self._fridge.direction_for_cell_x(x_mm))


class DemoFridge:
    """Sliding fridge door in front of the whole back side."""

    def __init__(
        self,
        motorcontroller: Controller,
        params: DemoFridgeSettings,
        is_fully_retracted: Callable[[], Awaitable[bool]],
        safety=None,
        *,
        is_rotated_back: Callable[[], Awaitable[bool]] | None = None,
        is_tool_straight: Callable[[], Awaitable[bool]] | None = None,
        retract_tool: Callable[[], Awaitable[None]] | None = None,
        x_axis_middle_mm: Callable[[], float] | None = None,
        gpio=None,
    ) -> None:
        if params.motor is None or params.motor.enabled is False:
            raise ConfigError("Demo fridge motor must be configured and enabled")

        self._params = params
        home_limit_input = None
        if (
            params.motor.limit_switches_enabled is True
            and gpio is not None
            and gpio.has_pin(FRIDGE_HOME_LIMIT_PIN)
        ):
            home_limit_input = gpio.input(FRIDGE_HOME_LIMIT_PIN)
        self._door = Motor(motorcontroller, params.motor, safety, home_limit_input=home_limit_input)
        self._is_fully_retracted = is_fully_retracted
        self._is_rotated_back = is_rotated_back
        self._is_tool_straight = is_tool_straight
        self._retract_tool = retract_tool
        self._x_axis_middle_mm = x_axis_middle_mm
        self._logger = logging.getLogger(__name__).getChild("DemoFridge")
        self._motion_lock = asyncio.Lock()
        self._is_closed = False
        self._open_direction: DoorDirection | None = None
        self._measured_edges_mm: dict[DoorDirection, float] = {}
        self._init_reporter: Optional[
            Callable[[str, str, str, Optional[str], Optional[str], Optional[dict[str, object]]], None]
        ] = None

    def update_settings(self, params: DemoFridgeSettings) -> None:
        """Apply saved door calibration without reconstructing the hardware object."""
        if params.motor is None or params.motor.enabled is False:
            raise ConfigError("Demo fridge motor must be configured and enabled")

        self._params = params
        self._door._params = params.motor
        # Reached under the old positions.
        self._open_direction = None
        self._measured_edges_mm.clear()

    def is_fridge_cell(self, location: StorageModuleCellLocation) -> bool:
        return location.side == StorageModuleSide.BACK

    def is_homed(self) -> bool:
        return self._door.is_homed()

    @property
    def is_closed(self) -> bool:
        """Whether the last door move ended at the closed position."""
        return self._is_closed

    def expected_edge_x_mm(self, direction: DoorDirection) -> float:
        """Tool X where the open door's leading edge should be, from its calibrated travel."""
        travel_mm = abs(self.position_for_name(direction) - self.position_for_name("center"))
        past_centre_mm = travel_mm - DOOR_HALF_WIDTH_MM
        middle_mm = self.x_axis_middle_mm()
        return middle_mm + past_centre_mm if direction == "right" else middle_mm - past_centre_mm

    def opens_fully(self) -> bool:
        """Whether both calibrated open positions clear their half of the fridge."""
        middle_mm = self.x_axis_middle_mm()
        return (
            self.expected_edge_x_mm("right") >= middle_mm - DOOR_MAX_SHORT_OF_CENTRE_MM
            and self.expected_edge_x_mm("left") <= middle_mm + DOOR_MAX_SHORT_OF_CENTRE_MM
        )

    def record_measured_edge(self, direction: DoorDirection, x_mm: float) -> None:
        self._measured_edges_mm[direction] = float(x_mm)

    def blocked_x_range_mm(self) -> tuple[float, float]:
        """Tool X range around the centre where the body would hit the open door's edge.

        Picking a fridge cell takes the body past the door's face, so the door has to clear the
        body's half width beside the cell, whichever way it opens.
        """
        reach_mm = TOOL_HALF_WIDTH_MM + TOOL_DOOR_CLEARANCE_MM
        return self._edge_x_mm("right") - reach_mm, self._edge_x_mm("left") + reach_mm

    def _edge_x_mm(self, direction: DoorDirection) -> float:
        return self._measured_edges_mm.get(direction, self.expected_edge_x_mm(direction))

    def is_blocked_x(self, x_mm: float) -> bool:
        low_mm, high_mm = self.blocked_x_range_mm()
        return low_mm < float(x_mm) < high_mm

    def turn_x_mm(self, x_mm: float) -> float:
        """The X nearest `x_mm`, on the same side of the middle, where the tool can turn past the
        door opened for it."""
        if self.direction_for_cell_x(x_mm) == "right":
            turn_x_mm = min(x_mm, self._edge_x_mm("right") - TURN_EDGE_CLEARANCE_MM["right"])
        else:
            turn_x_mm = max(x_mm, self._edge_x_mm("left") + TURN_EDGE_CLEARANCE_MM["left"])
        return x_mm if abs(turn_x_mm - x_mm) <= TURN_X_TOLERANCE_MM else turn_x_mm

    def is_open_for_turn(self, x_mm: float) -> bool:
        """Whether the door now stands clear of a tool turning at `x_mm`."""
        return (
            self._door.is_homed() is True
            and self._open_direction == self.direction_for_cell_x(x_mm)
            and self.turn_x_mm(x_mm) == x_mm
        )

    @contextlib.asynccontextmanager
    async def open_for_turn(self, x_mm: float) -> AsyncIterator[None]:
        """Hold the door clear of a tool turning at `x_mm`, then put it back where it was.

        The caller has checked that the tool is retracted. A door that lost its position homes
        first and ends closed. After an error the door stays open: the tool may be mid-turn.
        """
        if self.is_open_for_turn(x_mm):
            yield
            return
        if self.turn_x_mm(x_mm) != x_mm:
            raise RotationClearanceError(
                f"x_axis={x_mm:.3f}mm is too close to the open fridge door to rotate"
            )

        open_mm = self.position_for_name(self.direction_for_cell_x(x_mm))
        return_mm = self.position_for_name("center")
        if self._door.is_homed() is True and self._is_closed is False:
            return_mm = float(await self._door.get_position())
        await self._prepare_tool_for_door_motion()
        try:
            async with self._motion_lock:
                if self._door.is_homed() is not True:
                    self._is_closed = False
                    self._open_direction = None
                    await self._door.home()
                await self._move_door_to_locked(open_mm)
        except Exception as exc:
            raise MotorError(f"Failed to open fridge door for a tool turn: {exc}") from exc
        yield
        await self.move_door_to(return_mm)

    @contextlib.asynccontextmanager
    async def door_session(self) -> AsyncIterator[FridgeDoorSession]:
        """Work inside the fridge for as long as the block runs, then close the door.

        After an error the door closes only over a tool confirmed retracted; otherwise it stays
        open for the caller to require a home. A cancellation moves nothing: it is an abort, which
        homes the door itself, or an emergency stop.
        """
        try:
            yield FridgeDoorSession(self)
        except Exception:
            await self._close_after_failure()
            raise
        await self.close_door()

    async def _close_after_failure(self) -> None:
        if self._is_closed is True:
            return
        try:
            if await self._is_fully_retracted() is True:
                await self.close_door()
                return
        except Exception as exc:
            self._logger.warning("Failed to close the fridge door after an error", exc_info=exc)
        self._logger.error("Fridge door remains open after an error")

    def _emit_init(
        self,
        phase: str,
        detail: str = "",
        reason: Optional[str] = None,
        code: Optional[str] = None,
        params: Optional[dict[str, object]] = None,
    ) -> None:
        if self._init_reporter is None:
            return
        try:
            self._init_reporter(MotorName.FRIDGE_DOOR, phase, detail, reason, code, params)
        except Exception:
            pass

    async def configure(self, *, isolate: bool = False, home_on_init: bool = True) -> None:
        self._emit_init("configuring")
        try:
            await self._door.configure()
        except Exception as exc:
            self._emit_init("failed", code="fridge_motor_start_failed")
            if isolate is True:
                self._logger.warning("init fridge door configure failed", exc_info=exc)
                return
            raise MotorError(f"Fridge door configuration failed: {exc}") from exc

        if home_on_init is not True or self._params.enabled is not True:
            self._emit_init("ready")
            return
        try:
            await self.home_door()
        except Exception as exc:
            if isolate is not True:
                raise
            self._logger.warning("init fridge door home failed", exc_info=exc)

    async def stop(self) -> None:
        try:
            await self._door.stop()
        except Exception as exc:
            raise MotorError(f"Failed to stop fridge door: {exc}") from exc

    def cleanup(self) -> None:
        self._door.cleanup()

    async def _require_tool_retracted(self) -> None:
        try:
            is_retracted = await self._is_fully_retracted()
        except Exception as exc:
            raise FridgeSafetyError(
                "Cannot verify tool retraction before moving fridge door"
            ) from exc
        if is_retracted is not True:
            raise FridgeSafetyError(
                "Tool must be fully retracted before moving fridge door"
            )

    async def _require_tool_straight(self) -> None:
        """Between front and back the tool's back stands in the door's path."""
        if self._is_tool_straight is None:
            return
        try:
            is_straight = await self._is_tool_straight()
        except Exception as exc:
            raise FridgeSafetyError(
                "Cannot verify tool rotation before moving fridge door"
            ) from exc
        if is_straight is not True:
            raise FridgeSafetyError(
                "Tool must be turned to the front or back before moving fridge door"
            )

    async def _prepare_tool_for_door_motion(self) -> None:
        # Preserve the original guard for lightweight callers that do not have
        # access to rotation state. Robot runtime always supplies both callbacks.
        if self._is_rotated_back is None:
            await self._require_tool_retracted()
            return

        try:
            is_rotated_back = await self._is_rotated_back()
        except Exception as exc:
            raise FridgeSafetyError(
                "Cannot verify tool rotation before moving fridge door"
            ) from exc

        if is_rotated_back is not True:
            return

        try:
            is_retracted = await self._is_fully_retracted()
        except Exception as exc:
            raise FridgeSafetyError(
                "Cannot verify tool retraction before moving fridge door"
            ) from exc

        if is_retracted is True:
            return
        if self._retract_tool is None:
            raise FridgeSafetyError(
                "Tool must be fully retracted before moving fridge door"
            )

        # A failed retract is a motion fault, not a refusal: it propagates as the tool raised it,
        # so the worker crashes and homes the tool instead of reporting a plain failure.
        await self._retract_tool()

        await self._require_tool_retracted()

    async def home_door(self) -> None:
        try:
            await self._require_tool_straight()
            await self._prepare_tool_for_door_motion()
            async with self._motion_lock:
                self._is_closed = False
                self._open_direction = None
                await self._door.home()
                await self._move_door_to_locked(self.position_for_name("center"))
            self._emit_init("ready")
        except FridgeSafetyError:
            self._emit_init("failed", detail="home", code="fridge_home_tool_not_retracted")
            raise
        except Exception as exc:
            self._emit_init("failed", detail="home", code="fridge_home_failed")
            raise MotorError(f"Failed to home fridge door: {exc}") from exc

    async def open_for_cell(
        self,
        location: StorageModuleCellLocation,
        *,
        cell_x_mm: float,
    ) -> None:
        if self.is_fridge_cell(location) is False:
            raise ConfigError(
                "Location is not in the fridge: "
                f"{location.side.value}:{location.shelf_idx}:{location.cell_idx}"
            )
        await self.open_door(self.direction_for_cell_x(cell_x_mm))

    def x_axis_middle_mm(self) -> float:
        if self._x_axis_middle_mm is None:
            raise ConfigError(
                "Cannot select fridge door direction without the X-axis travel limits"
            )
        return float(self._x_axis_middle_mm())

    def direction_for_cell_x(self, cell_x_mm: float) -> DoorDirection:
        """Return the door direction that exposes a cell at the given X coordinate.

        The door slides past the cell: cells left of the X-axis travel midpoint
        open the door to the right and cells right of it open it to the left.
        """
        if float(cell_x_mm) < self.x_axis_middle_mm():
            return "right"
        return "left"

    async def open_door(self, direction: DoorDirection) -> None:
        await self.move_door_to_named(direction)

    def position_for_name(self, position: Literal["left", "center", "right"]) -> float:
        positions = self._params.door_positions_mm
        if positions is not None:
            return {
                "left": float(positions.open_left),
                "center": float(positions.closed),
                "right": float(positions.open_right),
            }[position]

        if position != "center":
            raise ConfigError("Fridge door positions have not been calibrated")

        motor = self._params.motor
        if motor is None:
            raise ConfigError("Fridge door motor has not been configured")
        return (float(motor.lower_lim) + float(motor.lim)) / 2.0

    async def move_door_to_named(
        self,
        position: Literal["left", "center", "right"],
    ) -> None:
        await self.move_door_to(self.position_for_name(position))

    async def _move_door_to_locked(self, target: float) -> None:
        motor = self._params.motor
        if motor is None:
            raise ConfigError("Fridge door motor has not been configured")
        self._is_closed = False
        self._open_direction = None
        await self._door.move_to_position(target, rpm=motor.rpm)
        self._is_closed = target == self.position_for_name("center")
        if self._params.door_positions_mm is not None:
            for direction in ("left", "right"):
                if target == self.position_for_name(direction):
                    self._open_direction = direction

    async def move_door_to(self, target: float) -> None:
        await self._require_tool_straight()
        await self._prepare_tool_for_door_motion()

        try:
            async with self._motion_lock:
                await self._move_door_to_locked(target)
        except Exception as exc:
            raise MotorError(f"Failed to move fridge door to {target}mm: {exc}") from exc

    async def close_door(self) -> None:
        try:
            await self.move_door_to_named("center")
        except (FridgeSafetyError, MotorError):
            raise
        except Exception as exc:
            raise MotorError(f"Failed to close fridge door: {exc}") from exc


def side_fridge(robot: object, side: StorageModuleSide) -> DemoFridge | None:
    """The fridge the side's cells sit in, when the machine runs one."""
    return getattr(robot, "_fridge", None) if side == StorageModuleSide.BACK else None


def fridge_door_session(
    fridge: DemoFridge | None,
) -> contextlib.AbstractAsyncContextManager[FridgeDoorSession | None]:
    """`fridge.door_session()`, or a session of None for a side with no fridge."""
    return contextlib.nullcontext() if fridge is None else fridge.door_session()

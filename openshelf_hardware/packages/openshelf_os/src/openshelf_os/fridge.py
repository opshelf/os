from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Literal, Optional

from hardware.controller import SharedModbusController as Controller
from hardware.motors.motor import Motor
from openshelf_os.config.settings import DemoFridgeCellSettings, DemoFridgeSettings
from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import ConfigError, FridgeSafetyError, MotorError
from openshelf_os.storage import StorageModuleCellLocation

FRIDGE_HOME_LIMIT_PIN = "fridge_lim_min"


class DemoFridge:
    """Demo-only sliding fridge door and per-cell access configuration."""

    def __init__(
        self,
        motorcontroller: Controller,
        params: DemoFridgeSettings,
        is_fully_retracted: Callable[[], Awaitable[bool]],
        safety=None,
        *,
        is_rotated_back: Callable[[], Awaitable[bool]] | None = None,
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
        self._retract_tool = retract_tool
        self._x_axis_middle_mm = x_axis_middle_mm
        self._logger = logging.getLogger(__name__).getChild("DemoFridge")
        self._motion_lock = asyncio.Lock()
        self._init_reporter: Optional[
            Callable[[str, str, str, Optional[str], Optional[str], Optional[dict[str, object]]], None]
        ] = None
        self._cells = {
            self._location_key_from_config(cell): cell
            for cell in params.cells
        }

    def update_settings(self, params: DemoFridgeSettings) -> None:
        """Apply saved door calibration without reconstructing the hardware object."""
        if params.motor is None or params.motor.enabled is False:
            raise ConfigError("Demo fridge motor must be configured and enabled")

        self._params = params
        self._door._params = params.motor
        self._cells = {
            self._location_key_from_config(cell): cell
            for cell in params.cells
        }

    @staticmethod
    def _location_key_from_config(cell: DemoFridgeCellSettings) -> tuple[str, int, int]:
        location = cell.location
        return location.side, location.shelf_idx, location.cell_idx

    @staticmethod
    def _location_key(location: StorageModuleCellLocation) -> tuple[str, int, int]:
        return location.side.value, location.shelf_idx, location.cell_idx

    def cell_settings(
        self,
        location: StorageModuleCellLocation,
    ) -> DemoFridgeCellSettings | None:
        return self._cells.get(self._location_key(location))

    def is_fridge_cell(self, location: StorageModuleCellLocation) -> bool:
        return self.cell_settings(location) is not None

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
            await self._prepare_tool_for_door_motion()
            async with self._motion_lock:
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
        if self.cell_settings(location) is None:
            raise ConfigError(
                "Location is not configured as a demo fridge cell: "
                f"{location.side.value}:{location.shelf_idx}:{location.cell_idx}"
            )
        await self.open_door(self.direction_for_cell_x(cell_x_mm))

    def direction_for_cell_x(self, cell_x_mm: float) -> Literal["left", "right"]:
        """Return the door direction that exposes a cell at the given X coordinate.

        The door slides past the cell: cells left of the X-axis travel midpoint
        open the door to the right and cells right of it open it to the left.
        """
        if self._x_axis_middle_mm is None:
            raise ConfigError(
                "Cannot select fridge door direction without the X-axis travel limits"
            )

        if float(cell_x_mm) < float(self._x_axis_middle_mm()):
            return "right"
        return "left"

    async def open_door(self, direction: Literal["left", "right"]) -> None:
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
        await self._door.move_to_position(target, rpm=motor.rpm)

    async def move_door_to(self, target: float) -> None:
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

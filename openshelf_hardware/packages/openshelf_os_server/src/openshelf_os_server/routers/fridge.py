from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, status
from hardware.controller import SharedModbusController
from hardware.exceptions import ModbusError
from hardware.fridge_thermostat import (
	FridgeCommandNotApplied,
	FridgeReading,
	FridgeSettingRefused,
	FridgeSwitch,
	FridgeThermostat,
	FridgeUnitUnsupported,
)
from openshelf_os.config.models import ModbusBusConfig
from openshelf_os.operating_mode import OperatingMode
from pydantic import BaseModel, Field

from openshelf_os_server.documentation import response_docs
from openshelf_os_server.errors import CODE_MESSAGES, api_error
from openshelf_os_server.routers.auth_deps import get_current_user, require_permissions
from openshelf_os_server.settings import get_operating_mode, get_root_config

logger = logging.getLogger(__name__)

router = APIRouter(tags=["fridge"])

_thermostat: FridgeThermostat | None = None
_thermostat_bus: ModbusBusConfig | None = None


class FridgeStatus(BaseModel):
	enabled: bool = Field(description="Whether `robot.bus.fridge` is configured on this machine")
	reading: FridgeReading | None = Field(None, description="Live values in Celsius, or null when they could not be read")
	error: str | None = None
	error_code: str | None = None


class FridgeSwitchRequest(BaseModel):
	on: bool


class FridgeSettingRequest(BaseModel):
	value: float = Field(description="Degrees Celsius, minutes or hours, depending on the setting")


async def close_fridge_thermostat() -> None:
	"""Release the fridge's serial port."""
	global _thermostat, _thermostat_bus

	thermostat, _thermostat, _thermostat_bus = _thermostat, None, None
	if thermostat is not None:
		await thermostat.close()


async def get_fridge_thermostat() -> FridgeThermostat | None:
	"""The configured thermostat, rebuilt when its port settings change; None without a fridge."""
	global _thermostat, _thermostat_bus

	bus = get_root_config().robot.bus
	config = bus.fridge if bus is not None else None
	if config is None or get_operating_mode() == OperatingMode.mock:
		await close_fridge_thermostat()
		return None

	if _thermostat is None or _thermostat_bus != config:
		await close_fridge_thermostat()
		_thermostat_bus = config
		_thermostat = FridgeThermostat(
			SharedModbusController(
				port=config.port,
				baudrate=config.baudrate,
				parity=config.parity,
				timeout=config.timeout,
			)
		)
	return _thermostat


async def require_fridge_thermostat(
	thermostat: FridgeThermostat | None = Depends(get_fridge_thermostat),
) -> FridgeThermostat:
	if thermostat is None:
		raise api_error(status.HTTP_404_NOT_FOUND, "fridge_controller_not_configured", "")
	return thermostat


@router.get(
	"",
	response_model=FridgeStatus,
	dependencies=[Depends(get_current_user)],
	summary="Read the fridge",
	responses=response_docs(errors=(401,)),
)
async def get_fridge(
	thermostat: FridgeThermostat | None = Depends(get_fridge_thermostat),
) -> FridgeStatus:
	"""Read the fridge's temperatures, states and settings.

	Reads the thermostat live over its own serial port, independent of the robot. A machine
	without a fridge returns `enabled: false`. A fridge that does not answer, or whose panel is set to Fahrenheit, returns `200`
	with `reading: null` and the reason in `error_code`, so a polling page is not recorded as
	a failed request on every tick.
	"""
	if thermostat is None:
		return FridgeStatus(enabled=False)
	try:
		return FridgeStatus(enabled=True, reading=await thermostat.read())
	except (FridgeUnitUnsupported, ModbusError) as exc:
		# Polled every few seconds: no traceback per tick.
		logger.warning("Fridge read failed: %s", exc)
		code = "fridge_unit_fahrenheit" if isinstance(exc, FridgeUnitUnsupported) else "fridge_unreachable"
		return FridgeStatus(enabled=True, error=CODE_MESSAGES[code], error_code=code)


@router.post(
	"/switches/{switch}",
	response_model=FridgeReading,
	dependencies=[Depends(require_permissions("robot:control"))],
	summary="Switch a fridge function",
	responses=response_docs(errors=(401, 403, 404, 409, 503)),
)
async def set_fridge_switch(
	switch: FridgeSwitch,
	request: FridgeSwitchRequest,
	thermostat: FridgeThermostat = Depends(require_fridge_thermostat),
) -> FridgeReading:
	"""Switch the fridge's power, light, defog or defrost and return the new reading.

	`power: false` puts the fridge in standby, where nothing is cooled. The compressor has no
	switch of its own. Returns `409` when the fridge acknowledged the command but did not
	follow it, such as a defrost while the evaporator is already warm.
	"""
	try:
		return await thermostat.set_switch(switch, request.on)
	except FridgeUnitUnsupported as exc:
		logger.warning("Fridge switch refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "fridge_unit_fahrenheit", "") from exc
	except FridgeCommandNotApplied as exc:
		logger.warning("Fridge switch not applied", exc_info=exc)
		code = "fridge_defrost_refused" if switch is FridgeSwitch.DEFROST else "fridge_command_not_applied"
		raise api_error(status.HTTP_409_CONFLICT, code, "") from exc
	except ModbusError as exc:
		logger.warning("Fridge switch failed", exc_info=exc)
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "fridge_unreachable", "") from exc


@router.put(
	"/settings/{name}",
	response_model=FridgeReading,
	dependencies=[Depends(require_permissions("robot:control"))],
	summary="Change a fridge setting",
	responses=response_docs(errors=(400, 401, 403, 404, 409, 503)),
)
async def set_fridge_setting(
	name: str,
	request: FridgeSettingRequest,
	thermostat: FridgeThermostat = Depends(require_fridge_thermostat),
) -> FridgeReading:
	"""Change one fridge setting and return the new reading.

	Accepts the settings listed in the reading's `limits`, inside their range; the others can
	only be changed on the fridge's panel. The value is read back before this returns.
	"""
	try:
		return await thermostat.write_setting(name, request.value)
	except FridgeSettingRefused as exc:
		logger.warning("Fridge setting refused", exc_info=exc)
		raise api_error(status.HTTP_400_BAD_REQUEST, "fridge_setting_invalid", "") from exc
	except FridgeUnitUnsupported as exc:
		logger.warning("Fridge setting refused", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "fridge_unit_fahrenheit", "") from exc
	except FridgeCommandNotApplied as exc:
		logger.warning("Fridge setting not applied", exc_info=exc)
		raise api_error(status.HTTP_409_CONFLICT, "fridge_command_not_applied", "") from exc
	except ModbusError as exc:
		logger.warning("Fridge setting failed", exc_info=exc)
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "fridge_unreachable", "") from exc

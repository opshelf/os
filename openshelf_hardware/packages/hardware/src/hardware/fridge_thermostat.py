"""Driver for the SF-205R-A1 thermostat of the refrigerated cabinet.

Modbus RTU at 9600 8N1, which the controller cannot change; its address is set only on its
panel (parameter `Adr`). Settings are holding registers written one at a time, states are
read-only coils, and the four switches are separate write-only coils. Temperatures are signed
tenths of a degree. Source: SF-205R-A1 manual and its Modbus
protocol sheet of 2024-01-12.

Everything here is Celsius: a panel set to Fahrenheit is refused, not converted.
"""

from __future__ import annotations

import asyncio
import math
from enum import StrEnum
from typing import NamedTuple

from pydantic import BaseModel, Field

from hardware.controller import SharedModbusController

UNIT_ID = 1
REGISTER_COUNT = 21
COIL_COUNT = 11
UNIT_REGISTER = 20
# The protocol sheet asks for at least 50 ms between commands.
COMMAND_SPACING_S = 0.06
# How long a switched state may take to show up in the status coils.
APPLY_TIMEOUT_S = 1.5


class FridgeSwitch(StrEnum):
    POWER = "power"
    LIGHT = "light"
    DEFOG = "defog"
    DEFROST = "defrost"


_SWITCH_COILS = {
    FridgeSwitch.POWER: 20,
    FridgeSwitch.LIGHT: 21,
    FridgeSwitch.DEFOG: 22,
    FridgeSwitch.DEFROST: 23,
}


class _Setting(NamedTuple):
    register: int
    scale: int


_TENTHS, _WHOLE = 10, 1
_SETTINGS = {
    "target_temp": _Setting(2, _TENTHS),
    "target_min": _Setting(3, _TENTHS),
    "target_max": _Setting(4, _TENTHS),
    "differential": _Setting(5, _TENTHS),
    "compressor_delay_min": _Setting(6, _WHOLE),
    "cabinet_probe_offset": _Setting(7, _TENTHS),
    "defrost_probe_offset": _Setting(8, _TENTHS),
    "defrost_type": _Setting(9, _WHOLE),
    "defrost_duration_min": _Setting(10, _WHOLE),
    "defrost_interval_h": _Setting(11, _WHOLE),
    "defrost_end_temp": _Setting(12, _TENTHS),
    "defrost_display_lock": _Setting(13, _WHOLE),
    "drip_time_min": _Setting(14, _WHOLE),
    "fan_delay_min": _Setting(15, _WHOLE),
    "fan_mode": _Setting(16, _WHOLE),
    "high_alarm_temp": _Setting(17, _TENTHS),
    "low_alarm_temp": _Setting(18, _TENTHS),
    "alarm_delay_min": _Setting(19, _WHOLE),
}


class FridgeLimits(BaseModel):
    min: float
    max: float
    step: float


class FridgeReading(BaseModel):
    """One sample of the thermostat: temperatures, states and settings."""

    cabinet_temp: float | None = Field(description="Cabinet temperature in Celsius, or null while its probe is faulty")
    defrost_probe_temp: float | None = Field(
        description="Evaporator temperature in Celsius, or null while its probe is faulty"
    )
    power: bool = Field(description="False in standby: nothing is cooled")
    compressor: bool
    fan: bool
    light: bool
    defog: bool
    defrosting: bool = Field(description="A defrost is running, including the drip time after it")
    defrost_heater: bool
    cabinet_probe_fault: bool
    defrost_probe_fault: bool
    high_alarm: bool
    low_alarm: bool
    settings: dict[str, float] = Field(description="Every thermostat setting by name")
    limits: dict[str, FridgeLimits] = Field(
        description="Accepted range of each setting that can be changed through the API"
    )


class FridgeSettingRefused(ValueError):
    """The value or the setting is outside what may be written."""


class FridgeUnitUnsupported(RuntimeError):
    """The panel is set to Fahrenheit, so its numbers cannot be used as Celsius."""


class FridgeCommandNotApplied(RuntimeError):
    """The thermostat acknowledged a command but its state did not follow."""


def _limits(settings: dict[str, float]) -> dict[str, FridgeLimits]:
    """Ranges from the manual.

    The rest stays panel-only: those values belong to how the cabinet is built (defrost type,
    compressor protection, probe corrections, fan mode, the limits of the target itself).
    """
    return {
        "target_temp": FridgeLimits(min=settings["target_min"], max=settings["target_max"], step=0.1),
        "differential": FridgeLimits(min=1.0, max=10.0, step=0.1),
        "high_alarm_temp": FridgeLimits(min=settings["low_alarm_temp"], max=50.0, step=0.1),
        "low_alarm_temp": FridgeLimits(min=-45.0, max=settings["high_alarm_temp"], step=0.1),
        "alarm_delay_min": FridgeLimits(min=0, max=90, step=1),
        "defrost_interval_h": FridgeLimits(min=0, max=24, step=1),
        "defrost_duration_min": FridgeLimits(min=1, max=60, step=1),
        "defrost_end_temp": FridgeLimits(min=0.0, max=50.0, step=0.1),
    }


def _signed(register: int) -> int:
    return register - 0x1_0000 if register & 0x8000 else register


def _switch_state(reading: FridgeReading, switch: FridgeSwitch) -> bool:
    return {
        FridgeSwitch.POWER: reading.power,
        FridgeSwitch.LIGHT: reading.light,
        FridgeSwitch.DEFOG: reading.defog,
        FridgeSwitch.DEFROST: reading.defrosting,
    }[switch]


class FridgeThermostat:
    """The thermostat on its own serial port. Opens the port on first use and after a loss."""

    def __init__(self, controller: SharedModbusController) -> None:
        self._controller = controller
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._controller.close()

    async def read(self) -> FridgeReading:
        async with self._lock:
            return await self._read()

    async def set_switch(self, switch: FridgeSwitch, on: bool) -> FridgeReading:
        """Switch one output and return the state the thermostat reports afterwards."""
        async with self._lock:
            await self._read()  # refuses a Fahrenheit panel before anything is switched
            await self._controller.write_coil(UNIT_ID, _SWITCH_COILS[switch], on)
            self._space_commands()
            deadline = asyncio.get_running_loop().time() + APPLY_TIMEOUT_S
            while True:
                reading = await self._read()
                # A stopped defrost keeps reporting "defrosting" through its drip time.
                if _switch_state(reading, switch) is on or (switch is FridgeSwitch.DEFROST and on is False):
                    return reading
                if asyncio.get_running_loop().time() >= deadline:
                    raise FridgeCommandNotApplied(f"{switch.value} stayed {'off' if on else 'on'}")
                await asyncio.sleep(0.2)

    async def write_setting(self, name: str, value: float) -> FridgeReading:
        """Write one setting inside the limits of the current reading, and read it back."""
        async with self._lock:
            limits = (await self._read()).limits.get(name)
            if limits is None:
                raise FridgeSettingRefused(f"{name} cannot be written")
            setting = _SETTINGS[name]
            if not math.isfinite(value) or not limits.min <= value <= limits.max:
                raise FridgeSettingRefused(f"{name}={value} is outside {limits.min}..{limits.max}")
            raw = round(value * setting.scale)
            if abs(raw - value * setting.scale) > 1e-6:
                raise FridgeSettingRefused(f"{name}={value} is finer than {limits.step}")

            await self._controller.write_single_register(UNIT_ID, setting.register, raw & 0xFFFF)
            self._space_commands()
            after = await self._read()
            if round(after.settings[name] * setting.scale) != raw:
                raise FridgeCommandNotApplied(f"{name} reads {after.settings[name]} after writing {value}")
            return after

    async def _connect(self) -> None:
        client = self._controller.client
        if client is None or client.connected is not True:
            await self._controller.connect()

    def _space_commands(self) -> None:
        self._controller.hold_unit(UNIT_ID, COMMAND_SPACING_S)

    async def _read(self) -> FridgeReading:
        await self._connect()
        registers = await self._controller.read_holding_register_block(
            UNIT_ID, 0, REGISTER_COUNT, attempts=2
        )
        self._space_commands()
        coils = await self._controller.read_coils(UNIT_ID, 0, COIL_COUNT)
        self._space_commands()

        values = [_signed(register) for register in registers]
        if values[UNIT_REGISTER] == 1:
            raise FridgeUnitUnsupported("thermostat is set to Fahrenheit")
        settings = {name: values[item.register] / item.scale for name, item in _SETTINGS.items()}
        return FridgeReading(
            cabinet_temp=None if coils[0] else values[0] / 10,
            defrost_probe_temp=None if coils[1] else values[1] / 10,
            cabinet_probe_fault=coils[0],
            defrost_probe_fault=coils[1],
            high_alarm=coils[2],
            low_alarm=coils[3],
            compressor=coils[4],
            defrost_heater=coils[5],
            fan=coils[6],
            light=coils[7],
            defog=coils[8],
            defrosting=coils[9],
            power=coils[10],
            settings=settings,
            limits=_limits(settings),
        )

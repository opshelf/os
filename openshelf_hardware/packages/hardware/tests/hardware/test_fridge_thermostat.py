"""Writes to the fridge thermostat that could spoil its contents or report a state it is not in."""

from types import SimpleNamespace

import pytest

from hardware import fridge_thermostat
from hardware.fridge_thermostat import (
    FridgeCommandNotApplied,
    FridgeSettingRefused,
    FridgeSwitch,
    FridgeThermostat,
    FridgeUnitUnsupported,
)

# Read from a machine's fridge (lb5-1, 2026-12-30).
REGISTERS = [17, -12, 0, -20, 240, 50, 2, 0, 0, 0, 20, 3, 80, 1, 2, 1, 3, 500, -400, 60, 0]
COILS_ON = {4, 6, 7, 10}
SWITCH_STATES = {20: 10, 21: 7, 22: 8, 23: 9}


class FakeController:
    """The thermostat's registers and coils; `ignores_writes` acknowledges without applying."""

    def __init__(self) -> None:
        self.client = SimpleNamespace(connected=True)
        self.registers = [value & 0xFFFF for value in REGISTERS]
        self.coils = [index in COILS_ON for index in range(11)]
        self.ignores_writes = False
        self.writes: list[tuple[int, int]] = []

    def hold_unit(self, unit_id, seconds) -> None:
        pass

    async def read_holding_register_block(self, unit_id, address, count, attempts=3):
        return tuple(self.registers[address : address + count])

    async def read_coils(self, unit_id, address, count):
        return tuple(self.coils[address : address + count])

    async def write_single_register(self, unit_id, address, value) -> None:
        self.writes.append((address, value))
        if not self.ignores_writes:
            self.registers[address] = value

    async def write_coil(self, unit_id, address, value) -> None:
        if not self.ignores_writes:
            self.coils[SWITCH_STATES[address]] = value


@pytest.fixture
def controller(monkeypatch) -> FakeController:
    monkeypatch.setattr(fridge_thermostat, "APPLY_TIMEOUT_S", 0.0)
    return FakeController()


@pytest.mark.asyncio
async def test_negative_temperatures_survive_the_round_trip(controller) -> None:
    fridge = FridgeThermostat(controller)

    assert (await fridge.read()).defrost_probe_temp == -1.2
    assert (await fridge.write_setting("target_temp", -1.5)).settings["target_temp"] == -1.5
    assert controller.writes == [(2, 0xFFF1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, value",
    [
        ("target_temp", 24.1),  # above the panel's own upper limit
        ("target_temp", float("nan")),
        ("defrost_interval_h", 2.5),
        ("compressor_delay_min", 0),  # compressor protection is panel-only
    ],
)
async def test_unsafe_settings_never_reach_the_fridge(controller, name, value) -> None:
    with pytest.raises(FridgeSettingRefused):
        await FridgeThermostat(controller).write_setting(name, value)
    assert controller.writes == []


@pytest.mark.asyncio
async def test_a_fahrenheit_panel_is_never_read_or_written_as_celsius(controller) -> None:
    controller.registers[20] = 1
    with pytest.raises(FridgeUnitUnsupported):
        await FridgeThermostat(controller).read()
    with pytest.raises(FridgeUnitUnsupported):
        await FridgeThermostat(controller).write_setting("target_temp", 4)
    assert controller.writes == []


@pytest.mark.asyncio
async def test_an_acknowledged_change_the_fridge_ignores_is_an_error(controller) -> None:
    controller.ignores_writes = True
    fridge = FridgeThermostat(controller)

    with pytest.raises(FridgeCommandNotApplied):
        await fridge.write_setting("target_temp", 4)
    with pytest.raises(FridgeCommandNotApplied):
        await fridge.set_switch(FridgeSwitch.POWER, False)

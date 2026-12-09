"""The lb5-1 second-laser experiment (branch lb5-1-second-laser, never merged).

A second W9000 was fitted to the lb5-1 tool head for tray presence, at Modbus unit 10 on the
calibration laser's bus. What has to hold for every other machine: it is off unless the machine
config asks for it, and when it is asked for and silent it degrades one init component instead
of stopping the machine.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from openshelf_os.common import RootConfig
from openshelf_os.config.loader import config_requirement_issues
from openshelf_os.tool import Tool


MINIMAL_CONFIG_DICT = {
	"name": "test",
	"schema_version": 12,
	"version": "0.1.0",
	"robot": {
		"tool": {
			"parameters": {
				"IDLE_POSITION": [0, 0],
				"PICKUP_POSITION_L": [0, 0],
				"PICKUP_POSITION_H": [0, 0],
				"PICKUP_POSITION_MULTI_ITEM": [0, 0],
				"SCAN_POSITION": [0, 0],
				"STAGE_EXTENSION_IO_BOX": 0,
				"STAGE_EXTENSION_IO_BOX_MULTI_ITEM": 0,
				"STAGE_NUDGE": 0,
				"STAGE_EXTENSION_SHELF_FRONT": 0,
				"STAGE_EXTENSION_SHELF_BACK": 0,
				"Z_EXTENSION_PICK": 0,
				"Z_EXTENSION_PLACE": 0,
				"Z_EXTENSION_IO": 0,
				"Z_EXTENSION_IO_MULTI_ITEM": 0,
				"Z_MOVE_RPM": 1,
				"Z_MOVE_ACCEL": 1,
				"ROTATION_FRONT": 0,
				"ROTATION_BACK": 0,
			},
			"motors": [],
			"poe_camera": {"url": ""},
		},
		"grid": {"path": "storage.json"},
		"io": {"motors": []},
	},
	"auth": {"require_auth": False},
}

BUS = {"port": "/dev/null", "baudrate": 115200, "parity": "N", "timeout": 1.0}


class LaserBus:
	"""The shared laser bus: registers 0-1 carry a 32-bit distance pair; a silent unit never answers."""

	def __init__(self, silent_units=()) -> None:
		self.silent_units = set(silent_units)
		self.reads: list[int] = []

	async def read_holding_register_block(self, *, unit_id: int, address: int, count: int):
		self.reads.append(unit_id)
		if unit_id in self.silent_units:
			raise TimeoutError(f"no response from unit {unit_id}")
		return (0, 13250 if unit_id == 1 else 4100)


def configured(laser: dict | None = None, laser_tray: dict | None = None) -> RootConfig:
	data = copy.deepcopy(MINIMAL_CONFIG_DICT)
	if laser is not None:
		data["robot"]["tool"]["laser"] = {
			"enabled": True, "device_id": 1, "distance_register_index": 1, "distance_scale_mm": 0.01, **laser
		}
	if laser_tray is not None:
		data["robot"]["tool"]["laser_tray"] = {
			"enabled": True, "distance_register_index": 1, "distance_scale_mm": 0.01, **laser_tray
		}
	data["robot"]["bus"] = {"motor": BUS, "scale": BUS, "laser": BUS}
	return RootConfig.model_validate(data)


def test_the_second_laser_is_off_everywhere_and_unit_10_on_lb5_1() -> None:
	untouched = RootConfig.model_validate(copy.deepcopy(MINIMAL_CONFIG_DICT))
	assert untouched.robot.tool.laser_tray.enabled is False
	assert untouched.robot.tool.laser_tray.device_id == 10
	# Its defaults alone describe lb5-1: the engineer only writes that the second laser exists.
	lb5_1 = configured(laser={}, laser_tray={})
	assert lb5_1.robot.tool.laser_tray.device_id == 10
	assert lb5_1.robot.tool.laser_tray.distance_scale_mm == lb5_1.robot.tool.laser.distance_scale_mm
	assert config_requirement_issues(lb5_1) == []


def test_the_second_laser_needs_the_laser_bus_it_rides() -> None:
	data = copy.deepcopy(MINIMAL_CONFIG_DICT)
	data["robot"]["bus"] = {"motor": BUS, "scale": BUS}
	data["robot"]["tool"]["laser_tray"] = {"enabled": True, "distance_register_index": 1}
	issues = config_requirement_issues(RootConfig.model_validate(data))
	assert ("robot.bus.laser", "robot.bus.laser is required when robot.tool.laser_tray.enabled is True") in issues


def test_both_lasers_are_read_calibration_first() -> None:
	bus = LaserBus()
	tool = Tool(bus, bus, configured(laser={}, laser_tray={}).robot.tool)
	assert [(name, sensor.device_id) for name, sensor, _ in tool.laser_sensors()] == [("laser", 1), ("laser_tray", 10)]

	asyncio.run(tool._configure_laser_isolated(True))

	assert bus.reads == [1, 10]
	assert [(name, ready) for name, _, ready in tool.laser_sensors()] == [("laser", True), ("laser_tray", True)]
	assert asyncio.run(tool.get_laser_distance()) == pytest.approx(132.50)


def test_a_silent_second_laser_does_not_stop_the_machine() -> None:
	bus = LaserBus(silent_units={10})
	tool = Tool(bus, bus, configured(laser={}, laser_tray={}).robot.tool)
	reported: list[tuple[str, str]] = []
	tool._init_reporter = lambda component, phase, *_rest: reported.append((component, phase))

	asyncio.run(tool._configure_laser_isolated(True))

	# The calibration laser and the machine keep working; the tray laser reports itself as not ready.
	assert asyncio.run(tool.get_laser_distance()) == pytest.approx(132.50)
	assert [(name, ready) for name, _, ready in tool.laser_sensors()] == [("laser", True), ("laser_tray", False)]
	assert ("laser_tray", "failed") in reported

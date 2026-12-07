"""The laser scale fix (schema 12) must not move any gripper z on a machine already in service.

lb4a-4's real config and the per-cell wall depths its last runs recorded (decoded 10x small) are
replayed through the real decode, migration and z apply: a cell landing ~89mm deep, or a few mm
off, is what the migration exists to prevent.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hardware.laser import LaserSensor
from openshelf_os.config.root import RootConfig
from openshelf_os.config_migrations import runner
from openshelf_os.laser_calibration.core import get_wall_depth_to_gripper_z_model
from openshelf_os.laser_calibration.reference_offsets import derive_reference_offsets, stamped_datum_intercept_mm
from openshelf_os.laser_calibration.scan import ScanDetectedCell, ScanDetectedShelf
from openshelf_os.laser_calibration.staged_scan import apply_wall_depth_z_offsets
from openshelf_os.storage import CalibrationCoordinate, Cell, CellStatus, Dimensions, Shelf, StorageGrid, StorageModuleSide

FIXTURES = Path(__file__).parent / "fixtures"
SIDES = {StorageModuleSide.FRONT: "front", StorageModuleSide.BACK: "back"}


class RegisterBus:
	def __init__(self, low_word: int) -> None:
		self.low_word = low_word

	async def read_holding_register_block(self, *, unit_id: int, address: int, count: int) -> tuple[int, ...]:
		return (0, self.low_word)


def decode(raw_counts: int, laser_config) -> float:
	sensor = LaserSensor(
		RegisterBus(raw_counts),
		device_id=laser_config.device_id,
		read_function_code=laser_config.read_function_code,
		register_address=laser_config.register_address,
		register_count=laser_config.register_count,
		distance_register_index=laser_config.distance_register_index,
		distance_scale_mm=laser_config.distance_scale_mm,
	)
	return asyncio.run(sensor.read_distance_mm())


@pytest.fixture(scope="module")
def lb4a4():
	legacy = json.loads((FIXTURES / "lb4a-4-config.json").read_text())
	migrated, _ = runner.migrate_config(legacy)
	return legacy, RootConfig.model_validate(migrated), json.loads((FIXTURES / "lb4a-4-wall-depths.json").read_text())


def test_lb4a4_keeps_every_cell_z_through_the_configured_model(lb4a4, tmp_path) -> None:
	legacy, config, recorded = lb4a4
	assert legacy["robot"]["tool"]["laser"]["distance_scale_mm"] == 0.001
	laser = config.robot.tool.laser
	scan = config.robot.grid.scan
	# The scan pose is a separate per-machine change (lb4a-? laser moved 20mm back); untouched here.
	assert scan.laser_scan_pose_z_delta_from_place_mm == legacy["robot"]["grid"]["scan"]["laser_scan_pose_z_delta_from_place_mm"]
	metadata_path = tmp_path / "metadata.json"
	metadata_path.write_text("{}")

	for side, prefix in SIDES.items():
		legacy_model = legacy["robot"]["grid"]["scan"][f"{prefix}_wall_depth_to_gripper_z_model"]
		model = get_wall_depth_to_gripper_z_model(scan_config=scan, side=side)
		cells = recorded[side.value]
		walls_true = []
		for _, legacy_wall in cells:
			counts = round(legacy_wall / 0.001)
			true_mm = decode(counts, laser)
			# The register counts 0.01mm: 9830 counts read 9.83 before and are 98.3mm.
			assert true_mm == pytest.approx(counts / 100.0, abs=1e-9)
			walls_true.append(true_mm)

		shelf = SimpleNamespace(
			shelf_idx=0,
			cells=[
				SimpleNamespace(cell_idx=index, calibration_point=SimpleNamespace(x=x_mm, y=40.0, z_offset=0.0))
				for index, (x_mm, _) in enumerate(cells)
			],
		)
		lookup = {(0, index): SimpleNamespace(wall_depth_mm=wall) for index, wall in enumerate(walls_true)}
		with patch("openshelf_os.laser_calibration.staged_scan.build_candidate_lookup_by_cell", return_value=lookup):
			apply_wall_depth_z_offsets(
				analysis=SimpleNamespace(shelves=[]),
				scanned_shelves=[shelf],
				metadata_path=str(metadata_path),
				z_delta_mm=model.intercept_mm,
				wall_depth_gain=model.wall_depth_gain,
				z_delta_slope_per_mm=model.x_slope_mm_per_mm,
			)

		for cell, (x_mm, legacy_wall) in zip(shelf.cells, cells):
			legacy_z = legacy_wall + legacy_model["intercept_mm"] + legacy_model["x_slope_mm_per_mm"] * x_mm
			assert cell.calibration_point.z_offset == pytest.approx(legacy_z, abs=0.05)


def _detected(tool_x: float, tool_y: float) -> ScanDetectedCell:
	return ScanDetectedCell(
		shelf_idx=0, cell_idx=0, center_x_mm=tool_x - 51.0, center_y_mm=tool_y, tool_x_mm=tool_x, tool_y_mm=tool_y,
		width_mm=26.0, height_mm=30.0, point_count=20,
		bbox_x_min=tool_x - 64.0, bbox_x_max=tool_x - 38.0, bbox_y_min=tool_y - 15.0, bbox_y_max=tool_y + 15.0,
	)


def test_lb4a4_datum_rederives_the_same_intercept(lb4a4) -> None:
	"""lb4a-4 recalibrates from its hand-set F0:0 datum, which re-derives the intercept from the live
	wall reading; that must give the legacy intercept, or every cell moves on the next recalibration."""
	legacy, config, recorded = lb4a4
	scan = config.robot.grid.scan
	legacy_model = legacy["robot"]["grid"]["scan"]["front_wall_depth_to_gripper_z_model"]
	# F0:0 as stored on lb4a-4 (storage.json, 2026-11-22) and its hole's wall reading in that run.
	datum = Cell(
		cell_idx=0, status=CellStatus.AVAILABLE, item=None, is_manual=True,
		calibration_point=CalibrationCoordinate(x=327.5, y=39.0, s=0, z_offset=13.0, z_captured_at_stage_mm=46.905),
		dimensions=Dimensions(length=145.0, width=85.0, height=135.0),
	)
	grid = StorageGrid(filename="storage.json")
	grid.front_module = [Shelf(shelf_idx=0, cells=[datum])]
	datum_x_mm, legacy_wall = recorded["front_module"][0]
	correction = scan.front_gripper_xy_correction_mm
	detected = _detected(327.5 - correction.x_mm, 39.0 - correction.y_mm)
	analysis = SimpleNamespace(
		shelves=[ScanDetectedShelf(shelf_idx=0, center_y_mm=detected.tool_y_mm, shelf_width_mm=200.0, cells=[detected])],
		metadata_path=None,
		wall_depths_by_cell={(0, 0): decode(round(legacy_wall / 0.001), config.robot.tool.laser)},
	)

	result = derive_reference_offsets(
		grid=grid, analysis=analysis, side=StorageModuleSide.FRONT, scan_config=scan, candidates=[], stage_extension_mm=47.0,
	)

	legacy_intercept = 13.0 + 46.905 - 47.0 - legacy_wall - legacy_model["x_slope_mm_per_mm"] * 327.5
	assert stamped_datum_intercept_mm(result) == pytest.approx(legacy_intercept, abs=0.05)


@pytest.mark.parametrize(
	("scale", "intercept_mm", "expected"),
	[
		# A scale hand-set to 0.01 over a legacy fit would put every cell ~88mm deep at gain 1.
		pytest.param(0.01, None, 0.1, id="hand_set_scale_over_a_legacy_fit"),
		pytest.param(0.01, -86.0, 1.0, id="true_mm_fit_is_not_converted_twice"),
		pytest.param(0.01, -40.0, ValueError, id="fit_matching_neither_is_refused"),
		pytest.param("absent", None, 0.1, id="absent_key_was_the_legacy_default"),
		pytest.param(0.005, None, ValueError, id="unknown_scale_is_refused"),
	],
)
def test_v12_gives_each_model_the_gain_it_was_fitted_at(lb4a4, scale, intercept_mm, expected) -> None:
	legacy = copy.deepcopy(lb4a4[0])
	laser = legacy["robot"]["tool"]["laser"]
	if scale == "absent":
		del laser["distance_scale_mm"]
	else:
		laser["distance_scale_mm"] = scale
	if intercept_mm is not None:
		legacy["robot"]["grid"]["scan"]["front_wall_depth_to_gripper_z_model"]["intercept_mm"] = intercept_mm

	if expected is ValueError:
		with pytest.raises(ValueError, match="distance_scale_mm|fits neither"):
			runner.migrate_config(legacy)
		return

	config = RootConfig.model_validate(runner.migrate_config(legacy)[0])
	assert config.robot.tool.laser.distance_scale_mm == 0.01
	model = config.robot.grid.scan.front_wall_depth_to_gripper_z_model
	assert model.wall_depth_gain == expected
	assert model.intercept_mm == legacy["robot"]["grid"]["scan"]["front_wall_depth_to_gripper_z_model"]["intercept_mm"]

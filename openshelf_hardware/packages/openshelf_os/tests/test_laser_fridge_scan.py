"""Calibrating the fridge side against a simulated fridge: depth depends on the tool pose and on
where the door stands, so a pass at the wrong pose or behind the wrong half reads nothing."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import openshelf_os.fridge as fridge_module
import openshelf_os.laser_calibration.flying as flying_module
import pytest
from openshelf_os.config.laser_scan import (
	LaserScanConfig,
	LaserScanTaughtGeometryConfig,
	LaserScanXYOffsetConfig,
	LaserScanZOffsetModelConfig,
)
from openshelf_os.config.settings import DemoFridgeSettings
from openshelf_os.exceptions import FridgeDoorNotOpenError
from openshelf_os.fridge import DemoFridge
from openshelf_os.laser_calibration import (
	check_side_taught,
	disable_unreachable_cells,
	resolve_side_tool_geometry,
	run_grip_edge_sweep,
	run_staged_scan,
)
from openshelf_os.laser_calibration.flying import FlyingScanLine, FlyingScanSample
from openshelf_os.laser_calibration.fridge_scan import find_door_edge, fridge_scan_config
from openshelf_os.laser_calibration.scan import ScanBounds
from openshelf_os.storage import CalibrationCoordinate, Cell, CellStatus, Dimensions, Shelf, StorageModuleSide

BACK = StorageModuleSide.BACK
# lb5-1: X travel 0-950, door travel 814 with the door closed at 407.
X_MIDDLE_MM = 475.0
DOOR = {"open_left": 2.5, "closed": 407.0, "open_right": 811.5}
# Tool X minus beam X on the back side: laser offset 51 plus back correction -97.
SHIFT_MM = -46.0
SHELF_YS_MM = (100.0, 300.0)
CELL_XS_MM = (195.0, 305.0, 415.0, 535.0, 645.0, 755.0)
PARAMETERS = {
	"STAGE_EXTENSION_SHELF_FRONT": 48.0,
	"STAGE_EXTENSION_SHELF_BACK": 100.0,
	"SCAN_POSITION": SimpleNamespace(x=475.0, y=500.0),
	"ROTATION_FRONT": 0.0,
	"ROTATION_BACK": 180.0,
	"Z_EXTENSION_PLACE": 160.5,
}


def scan_config() -> LaserScanConfig:
	return LaserScanConfig(
		laser_offset_x_mm=51.0,
		laser_offset_y_mm=0.0,
		laser_scan_pose_stage_mm=13.0,
		laser_scan_pose_z_delta_from_place_mm=-40.5,
		back_gripper_xy_correction_mm=LaserScanXYOffsetConfig(x_mm=-97.0, y_mm=0.0),
	)


class World:
	"""The door, the tool and what the laser reads; `events` is the order things moved in."""

	def __init__(self, monkeypatch, *, positions: dict[str, float] = DOOR) -> None:
		self.events: list[str] = []
		self.door_mm = positions["closed"]
		self.stage_mm = 0.0
		self.x_mm = 0.0
		self.y_mm = 0.0
		# How far short of its target the door stops without the motor noticing.
		self.door_slip_mm = 0.0
		self.fail_line: tuple[str, BaseException] | None = None
		motor = SimpleNamespace(
			move_to_position=self._move_door, is_homed=lambda: True, home=AsyncMock(), stop=AsyncMock()
		)
		monkeypatch.setattr(fridge_module, "Motor", lambda *_args, **_kwargs: motor)
		settings = DemoFridgeSettings.model_validate(
			{
				"enabled": True,
				"motor": {
					"motor_name": "fridge_door",
					"motor_id": 20,
					"Ip": 36,
					"rpm": 200,
					"dr": 0,
					"mpr": 80,
					"accel": 3000,
					"ret_rpm": 64,
					"lim": 814,
				},
				"door_positions_mm": positions,
			}
		)
		self.fridge = DemoFridge(
			AsyncMock(), settings, AsyncMock(side_effect=self._is_retracted), x_axis_middle_mm=lambda: X_MIDDLE_MM
		)
		self.is_retraction_known = True
		self.tool = SimpleNamespace(
			retract=self._retract,
			gantry_wait=self._gantry_wait,
			get_param=AsyncMock(side_effect=PARAMETERS.get),
			get_laser_distance=AsyncMock(side_effect=lambda **_kwargs: self.depth(self.x_mm, self.y_mm)),
			_mx=SimpleNamespace(
				_params=SimpleNamespace(lower_lim=0.0, lim=950.0, mpr=80.0),
				move_to_position_no_wait=lambda mm: ("x_mm", mm),
			),
			_my=SimpleNamespace(
				_params=SimpleNamespace(mpr=80.0),
				get_position=AsyncMock(side_effect=lambda: self.y_mm),
				move_to_position_no_wait=lambda mm: ("y_mm", mm),
				get_brake_output_diagnostics=AsyncMock(return_value={"register_function": 0, "output_state": 0}),
			),
		)
		monkeypatch.setattr("openshelf_os.laser_calibration.enter_scan_mode", self._enter_scan_mode)
		monkeypatch.setattr(flying_module, "scan_axis_flying", self._fly)

	async def _is_retracted(self) -> bool:
		return self.is_retraction_known and self.stage_mm == 0.0

	async def _move_door(self, target_mm: float, **_kwargs) -> None:
		name = {value: key for key, value in DOOR.items()}.get(target_mm, str(target_mm))
		self.events.append(f"door {name}")
		slip_mm = 0.0 if name == "closed" else self.door_slip_mm
		self.door_mm = target_mm - slip_mm if target_mm > DOOR["closed"] else target_mm + slip_mm

	async def _retract(self) -> None:
		if self.stage_mm != 0.0:
			self.events.append("retract")
		self.stage_mm = 0.0

	async def _enter_scan_mode(self, _tool, _side, config) -> None:
		self.stage_mm = config.laser_scan_pose_stage_mm
		self.events.append(f"pose {self.stage_mm:.0f}")

	async def _gantry_wait(self, *, starts=None, **_kwargs) -> None:
		for name, mm in (starts or {}).values():
			setattr(self, name, mm)

	async def _fly(self, *, axis, start_mm, end_mm, fixed_mm, progress_label, rpm, **_kwargs) -> FlyingScanLine:
		if self.fail_line is not None and progress_label.startswith(self.fail_line[0]):
			raise self.fail_line[1]

		step_mm = 0.5 if end_mm >= start_mm else -0.5
		samples = []

		for idx in range(int(abs(end_mm - start_mm) / 0.5) + 1):
			mm = start_mm + idx * step_mm
			depth_mm = self.depth(mm, fixed_mm) if axis == "x" else self.depth(fixed_mm, mm)
			samples.append(FlyingScanSample(position_mm=mm, depth_mm=depth_mm, elapsed_s=idx * 0.01))

		if axis == "y" and "scout" in progress_label:
			self.events.append(f"scout x={fixed_mm:.0f}")

		self.x_mm, self.y_mm = (end_mm, fixed_mm) if axis == "x" else (fixed_mm, end_mm)
		return FlyingScanLine(axis=axis, fixed_mm=fixed_mm, start_mm=start_mm, end_mm=end_mm, rpm=rpm, samples=samples)

	def depth(self, beam_x_mm: float, y_mm: float) -> float:
		tool_x_mm = beam_x_mm + SHIFT_MM
		door_centre_mm = X_MIDDLE_MM + self.door_mm - DOOR["closed"]
		wall_mm = 163.0

		if abs(tool_x_mm - door_centre_mm) <= 390.0:
			wall_mm = 112.0
		elif abs(tool_x_mm - X_MIDDLE_MM) > 342.0:
			return 0.0
		else:
			height_mm = next((y_mm - shelf for shelf in SHELF_YS_MM if 0.0 <= y_mm - shelf <= 80.0), None)

			if height_mm is None:
				return 0.0

			if 20.0 <= height_mm <= 50.0 and any(abs(tool_x_mm - cell) <= 13.0 for cell in CELL_XS_MM):
				return 0.0

		reading_mm = wall_mm - self.stage_mm
		return reading_mm if 60.0 <= reading_mm <= 140.0 else 0.0

	async def scan(self, tmp_path: Path):
		return await run_staged_scan(
			robot=SimpleNamespace(_tool=self.tool, _fridge=self.fridge),
			side=BACK,
			bounds=ScanBounds(x_min=0.0, x_max=950.0, y_min=0.0, y_max=500.0),
			fine_step_mm=2.0,
			settle_ms=0,
			samples_per_point=1,
			coarse_settle_ms=0,
			coarse_samples_per_point=1,
			scan_config=scan_config(),
			scans_dir=str(tmp_path),
			run_parameters={},
			shelf_scout_only=False,
			known_shelf_edge_y=None,
		)


@pytest.mark.asyncio
async def test_both_door_passes_make_one_scan_of_the_whole_fridge(monkeypatch, tmp_path) -> None:
	world = World(monkeypatch)

	analysis = await world.scan(tmp_path)

	# A scan's tool X does not have the back side's gripper correction in it yet.
	assert [[cell.tool_x_mm - 97.0 for cell in shelf.cells] for shelf in analysis.shelves] == [
		pytest.approx(CELL_XS_MM, abs=1.0)
	] * 2
	# The door only moves over a retracted tool, the fridge pose only follows a measured edge, and
	# the shelves are scouted once.
	assert [event for event in world.events if event.startswith("scout") is False] == [
		"door open_right",
		"pose 13",
		"retract",
		"pose 45",
		"retract",
		"door open_left",
		"pose 13",
		"retract",
		"pose 45",
		"retract",
		"door closed",
	]
	assert len([event for event in world.events if event.startswith("scout")]) == 1
	assert world.fridge.is_closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("door_slip_mm", [60.0, 404.5])
async def test_a_door_that_did_not_open_stops_the_scan_before_the_fridge_pose(
	monkeypatch, tmp_path, door_slip_mm
) -> None:
	world = World(monkeypatch)
	world.door_slip_mm = door_slip_mm

	with pytest.raises(FridgeDoorNotOpenError):
		await world.scan(tmp_path)

	assert world.events == ["door open_right", "pose 13", "retract", "door closed"]


@pytest.mark.asyncio
async def test_a_failed_scan_leaves_the_door_open_unless_the_tool_is_known_retracted(monkeypatch, tmp_path) -> None:
	world = World(monkeypatch)

	async def fail_with_tool_unknown(*_args, **_kwargs):
		world.is_retraction_known = False
		raise RuntimeError("laser lost")

	monkeypatch.setattr("openshelf_os.laser_calibration.staged_scan.run_fine_scan_stage", fail_with_tool_unknown)

	with pytest.raises(RuntimeError, match="laser lost"):
		await world.scan(tmp_path)

	assert "door closed" not in world.events
	assert world.fridge.is_closed is False


@pytest.mark.asyncio
async def test_an_aborted_scan_never_moves_the_door(monkeypatch, tmp_path) -> None:
	world = World(monkeypatch)
	world.fail_line = ("fridge_door_left", asyncio.CancelledError())

	with pytest.raises(asyncio.CancelledError):
		await world.scan(tmp_path)

	assert [event for event in world.events if event.startswith("door")] == ["door open_right", "door open_left"]


def test_fridge_pose_keeps_the_body_outside_the_door_and_puts_the_rest_on_z() -> None:
	pose = fridge_scan_config(scan_config(), stage_front_mm=48.0, stage_back_mm=100.0)
	assert (pose.laser_scan_pose_stage_mm, pose.laser_scan_pose_z_delta_from_place_mm) == (45.0, -20.5)

	pose = fridge_scan_config(scan_config(), stage_front_mm=48.0, stage_back_mm=60.0)
	assert (pose.laser_scan_pose_stage_mm, pose.laser_scan_pose_z_delta_from_place_mm) == (25.0, -40.5)

	with pytest.raises(ValueError, match="must be longer"):
		fridge_scan_config(scan_config(), stage_front_mm=48.0, stage_back_mm=48.0)


def test_door_edge_survives_a_dropout_and_refuses_a_second_surface() -> None:
	positions = [float(x) for x in range(0, 200, 2)]
	face = [99.0 if x >= 100.0 else 0.0 for x in positions]
	assert find_door_edge(positions, face, "right") == 100.0

	with_dropout = list(face)
	with_dropout[70] = None
	assert find_door_edge(positions, with_dropout, "right") == 100.0

	with_second = [99.0 if x <= 20.0 else depth for x, depth in zip(positions, face, strict=True)]
	assert find_door_edge(positions, with_second, "right") is None


def test_cells_the_open_door_blocks_are_the_ones_disabled(monkeypatch) -> None:
	world = World(monkeypatch)
	shelf = Shelf(
		shelf_idx=0,
		cells=[
			Cell(
				cell_idx=idx,
				status=CellStatus.AVAILABLE,
				item=None,
				calibration_point=CalibrationCoordinate(x=x, y=100.0, z_offset=1.0, s=1),
				dimensions=Dimensions(width=40.0, height=50.0, length=60.0),
			)
			for idx, x in enumerate(CELL_XS_MM)
		],
	)

	disable_unreachable_cells(
		scanned_shelves=[shelf], x_axis_limit_mm=None, blocked_x_range_mm=world.fridge.blocked_x_range_mm()
	)

	assert [cell.cell_idx for cell in shelf.cells if cell.status == CellStatus.DISABLED] == [2, 3]


def test_door_positions_that_open_only_halfway_do_not_open_fully(monkeypatch) -> None:
	assert World(monkeypatch).fridge.opens_fully() is True
	# lb5-1 as found: open_left 200.
	assert World(monkeypatch, positions={**DOOR, "open_left": 200.0}).fridge.opens_fully() is False


def test_a_depth_constant_learned_at_the_shelf_pose_is_relearned_for_the_fridge() -> None:
	config = scan_config()

	def geometry(is_fridge: bool):
		return resolve_side_tool_geometry(
			scan_config=config, side=BACK, tool_parameters=PARAMETERS, is_fridge=is_fridge
		)

	def teach(is_fridge: bool) -> None:
		live = geometry(is_fridge)
		taught = LaserScanTaughtGeometryConfig(
			taught_at="2026-12-25",
			constant_x_mm=-97.0,
			constant_y_mm=0.0,
			constant_intercept_mm=-88.0,
			reference_rotation_deg=live.rotation_deg,
			reference_laser_offset_x_mm=live.laser_offset_x_mm,
			reference_laser_offset_y_mm=live.laser_offset_y_mm,
			reference_scan_pose_stage_mm=live.scan_pose_stage_mm,
			reference_scan_pose_z_delta_from_place_mm=live.scan_pose_z_delta_from_place_mm,
			reference_stage_mm=live.stage_extension_mm,
			reference_z_place_mm=live.z_place_mm,
		)
		config.back_gripper_xy_correction_mm = LaserScanXYOffsetConfig(x_mm=-97.0, y_mm=0.0, taught=taught)
		config.back_wall_depth_to_gripper_z_model = LaserScanZOffsetModelConfig(
			intercept_mm=-88.0,
			x_slope_mm_per_mm=0.0,
			wall_depth_gain=1.0,
			reference_stage_mm=100.0,
			reference_z_place_mm=160.5,
			taught=taught,
		)

	teach(is_fridge=False)
	assert check_side_taught(scan_config=config, side=BACK, geometry=geometry(False)).z_taught is True
	status = check_side_taught(scan_config=config, side=BACK, geometry=geometry(True))
	assert (status.xy_taught, status.z_taught) == (True, False)

	teach(is_fridge=True)
	assert check_side_taught(scan_config=config, side=BACK, geometry=geometry(True)).z_taught is True


@pytest.mark.asyncio
async def test_grip_edge_sweep_moves_the_door_once_per_side_and_skips_blocked_cells(monkeypatch) -> None:
	world = World(monkeypatch)
	probed: list[str] = []

	async def move_facing(coordinate, _position) -> None:
		world.events.append(f"cell {coordinate.x:.0f}")

	async def find_edge(_tool, *, label, **_kwargs) -> float:
		probed.append(label)
		return 6.0

	monkeypatch.setattr("openshelf_os.laser_calibration.grip_edge.find_grip_edge", find_edge)
	monkeypatch.setattr("openshelf_os.laser_calibration.grip_edge.find_last_grip", AsyncMock(return_value=None))
	shelves = [
		SimpleNamespace(
			shelf_idx=shelf_idx,
			center_y_mm=y_mm,
			cells=[
				SimpleNamespace(
					shelf_idx=shelf_idx, cell_idx=idx, center_x_mm=x - SHIFT_MM, tool_x_mm=x, tool_y_mm=y_mm
				)
				for idx, x in enumerate(CELL_XS_MM)
			],
		)
		for shelf_idx, y_mm in enumerate(SHELF_YS_MM)
	]

	result = await run_grip_edge_sweep(
		tool=SimpleNamespace(move_facing=move_facing, _gs=SimpleNamespace(safe_open=AsyncMock())),
		analysis=SimpleNamespace(shelves=shelves),
		wall_depths={(shelf, cell): 94.0 for shelf in range(2) for cell in range(6)},
		side=BACK,
		xy_offset=None,
		intercept_mm=-87.0,
		slope_per_mm=0.0,
		wall_depth_gain=1.0,
		excluded_cells=set(),
		fridge=world.fridge,
	)

	right, left = ["cell 305", "cell 195"], ["cell 645", "cell 755"]
	assert world.events == ["door open_right", *right, *right, "door open_left", *left, *left, "door closed"]
	assert len(result.samples) == len(probed) == 8

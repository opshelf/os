"""A laser rescan hands the robot a grid that still knows which cells hold items."""

import copy
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest_asyncio
from openshelf_os import laser_calibration as laser_module
from openshelf_os.common import Parameters
from openshelf_os.laser_calibration.scan import ScanDetectedCell, ScanDetectedShelf
from openshelf_os.robot.core import Robot
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellStatus,
    Dimensions,
    Shelf,
    StorageGrid,
    StorageModuleCellLocation,
    StorageModuleSide,
)
from openshelf_os_server.core.laser_auto_calibration import (
    LaserAutoCalibrationManager,
    LaserAutoCalibrationScope,
)
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.models import Item, ItemLocation
from openshelf_os_server.database.session import AsyncSessionLocal
from sqlalchemy import delete, select

MANUAL_X_MM = 354.0
MANUAL_Y_MM = 41.0
DETECTED_TOOL_X_MM = 358.0
DETECTED_TOOL_Y_MM = 44.0
CONFIGURED_OFFSET = (-1.0, 1.0)
SECOND_SHELF_IDX = 3
SECOND_SHELF_MANUAL_X_MM = 352.9
SECOND_SHELF_MANUAL_Y_MM = 640.2
SECOND_SHELF_DETECTED_TOOL_X_MM = 358.0
SECOND_SHELF_DETECTED_TOOL_Y_MM = 643.4


def _build_cell(*, cell_idx: int, x: float, y: float, is_manual: bool) -> Cell:
    return Cell(
        cell_idx=cell_idx,
        status=CellStatus.AVAILABLE,
        item=None,
        calibration_point=CalibrationCoordinate(x=x, y=y, s=0, z_offset=6.5),
        dimensions=Dimensions(length=400.0, width=26.0, height=30.0),
        is_manual=is_manual,
    )


def _build_source_grid(
    *, is_manual: bool = True, include_second_shelf: bool = False
) -> StorageGrid:
    grid = StorageGrid(filename="storage.json")
    shelves = [
        Shelf(
            shelf_idx=0,
            cells=[
                _build_cell(
                    cell_idx=0, x=MANUAL_X_MM, y=MANUAL_Y_MM, is_manual=is_manual
                ),
                _build_cell(
                    cell_idx=1,
                    x=DETECTED_TOOL_X_MM,
                    y=DETECTED_TOOL_Y_MM,
                    is_manual=False,
                ),
            ],
        )
    ]

    if include_second_shelf:
        shelves.append(
            Shelf(
                shelf_idx=SECOND_SHELF_IDX,
                cells=[
                    _build_cell(
                        cell_idx=0,
                        x=SECOND_SHELF_MANUAL_X_MM,
                        y=SECOND_SHELF_MANUAL_Y_MM,
                        is_manual=is_manual,
                    )
                ],
            )
        )

    grid.front_module = shelves
    return grid


def _build_analysis(*, include_second_shelf: bool = False) -> SimpleNamespace:
    shelves = [
        ScanDetectedShelf(
            shelf_idx=0,
            center_y_mm=DETECTED_TOOL_Y_MM,
            shelf_width_mm=200.0,
            cells=[
                ScanDetectedCell(
                    shelf_idx=0,
                    cell_idx=0,
                    center_x_mm=DETECTED_TOOL_X_MM - 51.0,
                    center_y_mm=DETECTED_TOOL_Y_MM,
                    tool_x_mm=DETECTED_TOOL_X_MM,
                    tool_y_mm=DETECTED_TOOL_Y_MM,
                    width_mm=26.0,
                    height_mm=30.0,
                    point_count=20,
                    bbox_x_min=DETECTED_TOOL_X_MM - 13.0,
                    bbox_x_max=DETECTED_TOOL_X_MM + 13.0,
                    bbox_y_min=DETECTED_TOOL_Y_MM - 15.0,
                    bbox_y_max=DETECTED_TOOL_Y_MM + 15.0,
                )
            ],
        )
    ]

    if include_second_shelf:
        shelves.append(
            ScanDetectedShelf(
                shelf_idx=SECOND_SHELF_IDX,
                center_y_mm=SECOND_SHELF_DETECTED_TOOL_Y_MM,
                shelf_width_mm=200.0,
                cells=[
                    ScanDetectedCell(
                        shelf_idx=SECOND_SHELF_IDX,
                        cell_idx=0,
                        center_x_mm=SECOND_SHELF_DETECTED_TOOL_X_MM - 51.0,
                        center_y_mm=SECOND_SHELF_DETECTED_TOOL_Y_MM,
                        tool_x_mm=SECOND_SHELF_DETECTED_TOOL_X_MM,
                        tool_y_mm=SECOND_SHELF_DETECTED_TOOL_Y_MM,
                        width_mm=26.0,
                        height_mm=30.0,
                        point_count=20,
                        bbox_x_min=SECOND_SHELF_DETECTED_TOOL_X_MM - 13.0,
                        bbox_x_max=SECOND_SHELF_DETECTED_TOOL_X_MM + 13.0,
                        bbox_y_min=SECOND_SHELF_DETECTED_TOOL_Y_MM - 15.0,
                        bbox_y_max=SECOND_SHELF_DETECTED_TOOL_Y_MM + 15.0,
                    )
                ],
            )
        )

    return SimpleNamespace(
        shelves=shelves,
        metadata_path=Path("/tmp/fake-reference-metadata.json"),
    )


def _build_parameters() -> Parameters:
    return Parameters.model_validate(
        {
            "IDLE_POSITION": [0, 0],
            "PICKUP_POSITION_L": [0, 0],
            "PICKUP_POSITION_H": [0, 0],
            "PICKUP_POSITION_MULTI_ITEM": [0, 0],
            "SCAN_POSITION": [0, 0],
            "STAGE_EXTENSION_IO_BOX": 0,
            "STAGE_EXTENSION_IO_BOX_MULTI_ITEM": 0,
            "STAGE_NUDGE": 0,
            "STAGE_EXTENSION_SHELF_FRONT": 47.0,
            "STAGE_EXTENSION_SHELF_BACK": 46.0,
            "Z_EXTENSION_PICK": 0,
            "Z_EXTENSION_PLACE": 160.5,
            "Z_EXTENSION_IO": 0,
            "Z_EXTENSION_IO_MULTI_ITEM": 0,
            "Z_MOVE_RPM": 1,
            "Z_MOVE_ACCEL": 1,
            "ROTATION_FRONT": 0,
            "ROTATION_BACK": 180,
        }
    )


def _build_root_config(scan_config: SimpleNamespace) -> SimpleNamespace:
    config = SimpleNamespace(
        robot=SimpleNamespace(
            tool=SimpleNamespace(parameters=_build_parameters()),
            grid=SimpleNamespace(path="storage.json", scan=scan_config),
        )
    )
    config.model_copy = lambda deep=True: copy.deepcopy(config)
    return config


def _build_scan_config(*, xy_offset: tuple[float, float]) -> SimpleNamespace:
    return SimpleNamespace(
        laser_offset_x_mm=51.0,
        laser_offset_y_mm=0.0,
        front_gripper_xy_correction_mm=SimpleNamespace(
            x_mm=xy_offset[0], y_mm=xy_offset[1]
        ),
        back_gripper_xy_correction_mm=None,
        front_wall_depth_to_gripper_z_model=None,
        back_wall_depth_to_gripper_z_model=None,
        z_stall_anchor_enabled=False,
    )


async def _clear_plate_a_and_cell() -> None:
    """The session DB is shared with modules that leave items at front 0/1, so clear both ways."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(ItemLocation).where(
                (
                    ItemLocation.item_id.in_(
                        select(Item.id).where(Item.barcode == "plate-a")
                    )
                )
                | (
                    (ItemLocation.side == "front_module")
                    & (ItemLocation.shelf_idx == 0)
                    & (ItemLocation.cell_idx == 1)
                )
            )
        )
        await session.execute(delete(Item).where(Item.barcode == "plate-a"))
        await session.commit()


@pytest_asyncio.fixture
async def stored_plate_a(seeded_db):
    await _clear_plate_a_and_cell()
    async with AsyncSessionLocal() as session:
        storage = StorageService(session)
        await storage.create_item(barcode="plate-a", name="plate-a", dimensions=None)
        await storage.add_item_location("plate-a", StorageModuleSide.FRONT, 0, 1)
    yield
    await _clear_plate_a_and_cell()


async def test_applied_rescan_keeps_stored_items_in_the_robot_grid(
    stored_plate_a, tmp_path: Path
) -> None:
    """Sentry OPENSHELF-API-CV: the apply swapped in the grid file, which holds no item occupancy,
    so a later store picked a cell the database still showed holding a plate."""
    grid_path = tmp_path / "storage.json"
    _build_source_grid().save_to_file(str(grid_path))
    occupied = StorageModuleCellLocation(
        side=StorageModuleSide.FRONT, shelf_idx=0, cell_idx=1
    )
    robot = SimpleNamespace(
        _grid=laser_module.load_grid(grid_path), _logger=MagicMock()
    )
    robot.sync_occupied_cells = MethodType(Robot.sync_occupied_cells, robot)
    robot.sync_occupied_cells([("front_module", 0, 1)])
    manager = LaserAutoCalibrationManager()
    manager._snapshot.requested_scope = LaserAutoCalibrationScope(
        mode="cell", side=StorageModuleSide.FRONT, shelf_idx=0, cell_idx=1
    )
    config = _build_root_config(_build_scan_config(xy_offset=CONFIGURED_OFFSET))
    analysis = _build_analysis()

    with (
        patch(
            "openshelf_os_server.core.laser_auto_calibration.get_root_config",
            return_value=config,
        ),
        patch(
            "openshelf_os_server.core.laser_auto_calibration.apply_runner.get_root_config",
            return_value=config,
        ),
        patch(
            "openshelf_os_server.core.laser_auto_calibration.resolve_grid_path",
            return_value=str(grid_path),
        ),
        patch(
            "openshelf_os_server.core.laser_auto_calibration.laser_module.find_detected_cell_for_candidate",
            return_value=analysis.shelves[0].cells[0],
        ),
        patch(
            "openshelf_os_server.core.laser_auto_calibration.laser_module.apply_single_cell_rescan"
        ),
    ):
        await manager._persist_single_cell_result(
            SimpleNamespace(_robot=robot),
            StorageModuleSide.FRONT,
            analysis,
            SimpleNamespace(shelf_idx=0, cell_idx=1),
            MagicMock(),
        )

    assert robot._grid.get_cell(occupied).status == CellStatus.OCCUPIED

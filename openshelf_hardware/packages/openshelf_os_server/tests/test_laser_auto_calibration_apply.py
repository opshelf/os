"""A full-side laser apply through the server, driven with the recorded lb4a-9 runs.

The 2026-11-24 scans teach the pre-ship grid; the 2026-12-10 scans, which moved every cell
by 2 to 3mm, are applied like any other run: nothing waits on an operator, no cell is a
reference, and after the scan nothing but a side with no opening is refused. A side whose
layout the scan finds unchanged keeps its sizes, statuses and items; a changed one is reset,
item locations included.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openshelf_os import laser_calibration as laser_module
from openshelf_os.config.laser_scan import LaserScanZOffsetModelConfig
from openshelf_os.laser_calibration.grip_edge import GripEdgeResult, GripEdgeSample
from openshelf_os.storage import CellStatus, Dimensions, StorageGrid, StorageModuleSide
from openshelf_os_server.core.laser_auto_calibration import (
    LaserAutoCalibrationManager,
    LaserAutoCalibrationScope,
    _sync_patch_targets,
    apply_runner,
)
from openshelf_os_server.core.laser_auto_calibration.apply_runner import (
    _keep_rescanned_sizes,
    _kept_cells as real_kept_cells,
    _occupied_cells as real_occupied_cells,
)
from openshelf_os_server.core.laser_auto_calibration.models import (
    _CompletedSideResult,
)
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.database.models import Item, ItemLocation, StorageCellState
from openshelf_os_server.database.session import AsyncSessionLocal
from sqlalchemy import delete, select

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "openshelf_os" / "tests"))
import laser_replay

MACHINE = "lb4a-9"
PACKAGE = "openshelf_os_server.core.laser_auto_calibration"
UNSIZED = Dimensions(length=0.0, width=0.0, height=0.0)


class _RootConfig(SimpleNamespace):
    def model_copy(self, *, deep: bool = False) -> _RootConfig:
        return copy.deepcopy(self)


class _Machine:
    """A grid file, a config store and a robot that never moves."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.grid_path = tmp_path / "storage.development.json"
        laser_replay.build_grid(
            MACHINE, "before_dec10", filename=str(self.grid_path)
        ).save()
        tool = laser_replay.tool_parameters(MACHINE)
        parameters = {
            name: value for name, value in tool.items() if name != "z_axis_limit_mm"
        }
        self.config = _RootConfig(
            robot=SimpleNamespace(
                tool=SimpleNamespace(parameters=SimpleNamespace(**parameters)),
                grid=SimpleNamespace(
                    path=str(self.grid_path),
                    scan=laser_replay.build_scan_config(MACHINE, "before_dec10"),
                ),
            )
        )
        self.saved_versions: list[str | None] = []
        # Raised by the next versioned save, the one a commit makes; rollbacks save unversioned.
        self.save_error: Exception | None = None

        async def get_param(name: str) -> float:
            return parameters[name]

        self.robot = SimpleNamespace(
            _tool=SimpleNamespace(
                get_param=get_param,
                is_fully_retracted=AsyncMock(return_value=True),
                _mx=SimpleNamespace(_params=SimpleNamespace(lim=None)),
                _my=None,
                _mg=SimpleNamespace(
                    _params=SimpleNamespace(lim=tool["z_axis_limit_mm"])
                ),
            ),
            _grid=None,
            reload_parameters=MagicMock(),
            sync_occupied_cells=MagicMock(),
        )
        self.worker = SimpleNamespace(
            _robot=self.robot,
            set_needs_home=MagicMock(),
            get_status_snapshot=AsyncMock(return_value={}),
            refresh_tray_on_tool=AsyncMock(return_value=False),
        )
        self.manager = LaserAutoCalibrationManager()

    def save_root_config(self, next_config, version_id=None) -> None:
        if self.save_error is not None and version_id is not None:
            raise self.save_error
        self.config = next_config
        self.saved_versions.append(version_id)

    def grid(self) -> StorageGrid:
        return laser_module.load_grid(self.grid_path)

    async def run(self, run_suffix: str, *, back_analysis=None) -> None:
        """One module run over the recorded scans of both sides, back first as on the machine."""
        results = [
            _CompletedSideResult(
                side=laser_replay.SIDES[side_name],
                analysis=(
                    back_analysis
                    if side_name == "back" and back_analysis is not None
                    else laser_replay.build_analysis(
                        MACHINE, f"{side_name}_{run_suffix}", self.tmp_path
                    )
                ),
            )
            for side_name in ("back", "front")
        ]

        async def run_requested_scope(worker, _scope) -> None:
            await self.manager._persist_completed_results(worker, results)

        with (
            patch.object(self.manager, "_validate_requested_scope_config"),
            patch.object(self.manager, "_run_requested_scope", run_requested_scope),
        ):
            await self.manager.ensure_session_started(
                self.worker, LaserAutoCalibrationScope(mode="all")
            )
            await self.manager._task


@pytest.fixture
def machine(tmp_path: Path, seeded_db):
    lab = _Machine(tmp_path)

    with (
        patch(f"{PACKAGE}.get_root_config", side_effect=lambda: lab.config),
        patch(f"{PACKAGE}.save_root_config", side_effect=lab.save_root_config),
        patch(f"{PACKAGE}.resolve_grid_path", return_value=str(lab.grid_path)),
        # The consensus leaves out cells the database holds items in; this rack held none.
        patch.object(
            apply_runner, "_occupied_cells", AsyncMock(return_value=frozenset())
        ),
        patch.object(apply_runner, "_kept_cells", AsyncMock(return_value=frozenset())),
        patch.object(
            apply_runner, "_build_default_scans_dir", return_value=str(tmp_path)
        ),
    ):
        yield lab

    # The wrappers copy the patched names into the submodules and never restore them.
    _sync_patch_targets()


async def _taught(lab: _Machine) -> None:
    """lb4a-9 as shipped: the pre-ship grid taught from the 2026-11-24 scans."""
    await lab.run("nov24")


def _cells(grid: StorageGrid, side) -> dict:
    return {
        (shelf.shelf_idx, cell.cell_idx): cell
        for shelf in grid.get_side(side)
        for cell in shelf.cells
    }


def _all_cells(grid: StorageGrid) -> list:
    return [
        cell
        for side in laser_replay.SIDES.values()
        for cell in _cells(grid, side).values()
    ]


async def test_the_first_run_learns_the_constants_and_applies_each_side_under_its_own_version(
    machine: _Machine,
) -> None:
    before = machine.grid()

    await _taught(machine)

    snapshot = machine.manager._snapshot
    assert (snapshot.state, snapshot.error) == ("completed", None)
    assert [(side.side.value, side.mode) for side in snapshot.change_report.sides] == [
        ("back_module", "teach"),
        ("front_module", "teach"),
    ]
    # Each side is saved under its own version, its constants stamped with it.
    assert len(machine.saved_versions) == 2
    scan_config = machine.config.robot.grid.scan
    for name, version in (
        ("back", machine.saved_versions[0]),
        ("front", machine.saved_versions[1]),
    ):
        for block in (
            getattr(scan_config, f"{name}_gripper_xy_correction_mm"),
            getattr(scan_config, f"{name}_wall_depth_to_gripper_z_model"),
        ):
            assert block.taught is not None and block.taught.taught_at == version
    assert scan_config.front_wall_depth_to_gripper_z_model.wall_depth_gain == 1.0
    after = machine.grid()
    for side in laser_replay.SIDES.values():
        old, new = _cells(before, side), _cells(after, side)
        assert set(new) == set(old)
        # The same layout: every cell keeps its size and status; none is hand-set any more.
        for key, cell in old.items():
            assert (new[key].dimensions, new[key].status) == (
                cell.dimensions,
                cell.status,
            ), key
    assert not any(cell.is_manual for cell in _all_cells(after))
    assert [side.layout_changed for side in snapshot.change_report.sides] == [
        False,
        False,
    ]
    assert machine.robot._grid.front_module == after.front_module


async def test_a_run_after_transport_is_applied_without_asking_and_needs_no_hand_set_cell(
    machine: _Machine,
) -> None:
    await _taught(machine)
    config = machine.config
    before = machine.grid()

    await machine.run("dec10")

    snapshot = machine.manager._snapshot
    assert (snapshot.state, snapshot.error) == ("completed", None)
    assert [
        (side.mode, side.removed_cells) for side in snapshot.change_report.sides
    ] == [
        ("follow", []),
        ("follow", []),
    ]
    front_report = snapshot.change_report.sides[1]
    assert (
        front_report.common_shift_x_mm,
        front_report.common_shift_y_mm,
    ) == pytest.approx((-2.44, 1.53), abs=0.1)
    assert len(front_report.clamped_cells) == 11
    after = machine.grid()
    front = _cells(after, laser_replay.SIDES["front"])
    assert (front[(7, 0)].status, front[(7, 1)].status) == (
        CellStatus.MAINTENANCE,
        CellStatus.MAINTENANCE,
    )
    # Moved 2-3mm and one phantom opening: the same layout, so sizes stay; the phantom is unsized.
    assert [side.layout_changed for side in snapshot.change_report.sides] == [
        False,
        False,
    ]
    for side in laser_replay.SIDES.values():
        for key, cell in _cells(before, side).items():
            assert _cells(after, side)[key].dimensions == cell.dimensions, key
    assert (front[(7, 6)].status, front[(7, 6)].dimensions) == (
        CellStatus.AVAILABLE,
        UNSIZED,
    )
    assert not any(cell.is_manual for cell in _all_cells(after))
    # Following changes no constant.
    assert (
        machine.config.robot.grid.scan.model_dump()
        == config.robot.grid.scan.model_dump()
    )
    # With no hand-set cell left, and even with a constant unlearned again, the next run starts.
    scope = LaserAutoCalibrationScope(mode="all")
    _sync_patch_targets()
    machine.manager._validate_z_offset_sources(scope)
    machine.config = machine.config.model_copy(deep=True)
    machine.config.robot.grid.scan.front_gripper_xy_correction_mm.taught = None
    machine.manager._validate_z_offset_sources(scope)


async def test_a_side_that_cannot_be_applied_never_discards_the_other_sides_scan(
    machine: _Machine,
) -> None:
    await _taught(machine)
    before = machine.grid()
    empty_back = laser_replay.build_analysis(MACHINE, "back_dec10", machine.tmp_path)
    empty_back.shelves = []

    await machine.run("dec10", back_analysis=empty_back)

    snapshot = machine.manager._snapshot
    assert snapshot.state == "failed"
    assert [side.side.value for side in snapshot.change_report.sides] == [
        "front_module"
    ]
    after = machine.grid()
    assert after.back_module == before.back_module
    assert after.front_module != before.front_module
    assert len(machine.saved_versions) == 3


async def test_a_failed_grip_edge_sweep_fails_the_run_before_the_next_side_is_planned(
    machine: _Machine,
) -> None:
    await _taught(machine)
    machine.config = machine.config.model_copy(deep=True)
    machine.config.robot.grid.scan.z_stall_anchor_enabled = True
    before = machine.grid()
    versions_before = list(machine.saved_versions)
    sweep = AsyncMock(side_effect=ValueError("extended y out of bounds"))

    with (
        patch.object(laser_module, "run_grip_edge_sweep", sweep),
        patch.object(
            laser_module, "plan_side_apply", wraps=laser_module.plan_side_apply
        ) as plan_side_apply,
    ):
        await machine.run("dec10")

    snapshot = machine.manager._snapshot
    assert snapshot.state == "failed"
    assert snapshot.error_detail.phase == "apply"
    assert sweep.await_count == 1
    plan_side_apply.assert_not_called()
    assert machine.saved_versions == versions_before
    assert machine.grid() == before


@pytest.mark.parametrize("failing_step", ["config_save", "grid_install"])
async def test_a_commit_that_fails_restores_the_grid_and_owes_no_home(
    machine: _Machine, failing_step: str
) -> None:
    await _taught(machine)
    config = machine.config
    before = machine.grid().model_dump()
    failure = OSError("storage is read-only")
    install = AsyncMock(side_effect=failure if failing_step == "grid_install" else None)

    if failing_step == "config_save":
        machine.save_error = failure

    # The install runs after both files are saved: failing there must still restore them.
    with patch.object(apply_runner, "_install_applied_grid", install):
        await machine.run("dec10")

    assert machine.manager._snapshot.state == "failed"
    assert machine.grid().model_dump() == before
    assert machine.config is config
    machine.worker.set_needs_home.assert_not_called()


async def test_a_cell_rescan_applies_the_stored_constants_to_a_hand_set_cell_and_saves_no_config(
    machine: _Machine,
) -> None:
    await _taught(machine)
    config = machine.config
    grid = machine.grid()
    front = laser_replay.SIDES["front"]
    grid.front_module[0].cells[0].is_manual = True
    grid.save()
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)

    with (
        patch(
            f"{PACKAGE}.laser_module.find_detected_cell_for_candidate",
            return_value=analysis.shelves[0].cells[0],
        ),
        patch(f"{PACKAGE}.laser_module.apply_single_cell_rescan") as rescan,
    ):
        await machine.manager._persist_single_cell_result(
            machine.worker,
            front,
            analysis,
            SimpleNamespace(shelf_idx=0, cell_idx=0),
            MagicMock(),
        )

    rescan.assert_called_once()
    applied = rescan.call_args.kwargs
    assert applied["scan_config"].front_gripper_xy_correction_mm.x_mm == pytest.approx(
        config.robot.grid.scan.front_gripper_xy_correction_mm.x_mm
    )
    assert applied["grid"].front_module[0].cells[0].is_manual is False
    assert machine.config is config and len(machine.saved_versions) == 2


async def test_a_cell_scan_that_finds_a_returned_tray_records_it_as_back(
    machine: _Machine, seeded_db
) -> None:
    await _taught(machine)
    front = laser_replay.SIDES["front"]
    async with AsyncSessionLocal() as session:
        await session.execute(delete(StorageCellState))
        session.add(StorageCellState(side="front_module", shelf_idx=0, cell_idx=0, block="tray_out"))
        await session.commit()
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    _sync_patch_targets()

    async def scan(shift_mm: float) -> None:
        def move(*, grid, **_kwargs) -> None:
            grid.front_module[0].cells[0].calibration_point.x += shift_mm

        with (
            patch(
                f"{PACKAGE}.laser_module.find_detected_cell_for_candidate",
                return_value=analysis.shelves[0].cells[0],
            ),
            patch(f"{PACKAGE}.laser_module.apply_single_cell_rescan", side_effect=move),
        ):
            await machine.manager._persist_single_cell_result(
                machine.worker,
                front,
                analysis,
                SimpleNamespace(shelf_idx=0, cell_idx=0),
                MagicMock(),
                expect_all=True,
                trays_returned=True,
            )

    try:
        # The hole of a neighbour is not this cell's tray.
        with pytest.raises(ValueError, match="does not match the stored cells"):
            await scan(60.0)
        assert await _is_tray_out() is True
        await scan(1.0)
        assert await _is_tray_out() is False
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(delete(StorageCellState))
            await session.commit()


async def test_a_shelf_rescan_stores_z_past_reach_at_the_limit_and_keeps_sizes(
    machine: _Machine,
) -> None:
    await _taught(machine)
    front = laser_replay.SIDES["front"]
    sizes_before = {
        cell.cell_idx: cell.dimensions
        for cell in machine.grid().get_side(front)[0].cells
    }
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    lowest = min(
        (shelf for shelf in analysis.shelves if shelf.cells),
        key=lambda shelf: shelf.center_y_mm,
    )
    _sync_patch_targets()

    await machine.manager._persist_single_shelf_result(
        machine.worker, front, analysis.model_copy(update={"shelves": [lowest]}), 0
    )

    # lb4a-9 front shelf 0 after transport: three cells' faces put their z past the 18.5mm
    # reach, which the z motor would clamp silently on every pick.
    cells = {cell.cell_idx: cell for cell in machine.grid().get_side(front)[0].cells}
    for cell_idx in (1, 2, 3):
        assert cells[cell_idx].calibration_point.z_offset == pytest.approx(18.5)
        assert cells[
            cell_idx
        ].calibration_point.z_captured_at_stage_mm == pytest.approx(48.0)
    assert cells[4].calibration_point.z_offset < 18.5
    assert len(machine.saved_versions) == 2
    # The shelf moved 2-3mm and kept its layout, so every cell keeps its size, as on a full run.
    assert {
        cell_idx: cell.dimensions for cell_idx, cell in cells.items()
    } == sizes_before


@pytest.fixture
async def stale_shelf(seeded_db):
    """Front shelf 0 after a tray 60mm wider went in at cell 1 by hand, still recorded as out."""
    async with AsyncSessionLocal() as session:
        await session.execute(delete(StorageCellState))
        session.add_all(
            StorageCellState(
                side="front_module",
                shelf_idx=0,
                cell_idx=cell_idx,
                position_stale=True,
                expected_shift_mm=60.0,
                block="tray_out" if cell_idx == 1 else None,
            )
            for cell_idx in range(12)
        )
        await session.commit()
    yield
    async with AsyncSessionLocal() as session:
        await session.execute(delete(StorageCellState))
        await session.commit()


async def _stale_count() -> int:
    async with AsyncSessionLocal() as session:
        return len(
            (
                await session.scalars(
                    select(StorageCellState).where(StorageCellState.position_stale)
                )
            ).all()
        )


async def _is_tray_out() -> bool:
    async with AsyncSessionLocal() as session:
        blocks = await session.scalars(select(StorageCellState.block))
        return "tray_out" in blocks.all()


async def _rescan_front_shelf(machine: _Machine, change) -> None:
    """An all-or-nothing run over the recorded shelf 0, its detected cells changed first."""
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    lowest = min(
        (shelf for shelf in analysis.shelves if shelf.cells),
        key=lambda shelf: shelf.center_y_mm,
    ).model_copy(deep=True)
    lowest.cells = change(sorted(lowest.cells, key=lambda cell: cell.tool_x_mm))
    _sync_patch_targets()
    await machine.manager._persist_single_shelf_result(
        machine.worker,
        laser_replay.SIDES["front"],
        analysis.model_copy(update={"shelves": [lowest]}),
        0,
        expect_all=True,
        trays_returned=True,
    )


async def test_a_shelf_stays_blocked_when_the_robot_does_not_get_its_new_positions(
    machine: _Machine, stale_shelf
) -> None:
    await _taught(machine)
    with (
        patch.object(apply_runner, "_install_applied_grid", AsyncMock(side_effect=RuntimeError("read failed"))),
        pytest.raises(RuntimeError, match="read failed"),
    ):
        await _rescan_front_shelf(machine, lambda cells: cells)
    assert await _stale_count() == 12
    assert await _is_tray_out() is True


async def test_a_shelf_with_a_wider_tray_keeps_every_size_and_is_usable_again(
    machine: _Machine, stale_shelf
) -> None:
    await _taught(machine)
    # Tray measuring on: a run that expects every tray still keeps the sizes the operator declared.
    _sizes_on(machine)
    before = machine.grid().get_side(laser_replay.SIDES["front"])[0].cells

    def widen(cells):
        return cells[:1] + [
            cell.model_copy(update={"tool_x_mm": cell.tool_x_mm + 60.0})
            for cell in cells[1:]
        ]

    await _rescan_front_shelf(machine, widen)

    after = machine.grid().get_side(laser_replay.SIDES["front"])[0].cells
    assert [cell.dimensions for cell in after] == [cell.dimensions for cell in before]
    assert after[-1].calibration_point.x - before[-1].calibration_point.x > 50
    rescan = machine.manager._snapshot.rescan
    assert rescan.accepted and rescan.found == rescan.expected == len(before)
    # Only the cells this shelf has were taught again.
    assert await _stale_count() == 12 - len(before)
    assert await _is_tray_out() is False


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda cells: cells[1:], "count_mismatch"),
        # A missing tray and a false find elsewhere: the right number, on the wrong trays.
        (
            lambda cells: cells[1:]
            + [
                cells[-1].model_copy(
                    update={"tool_x_mm": cells[-1].tool_x_mm + 100.0, "cell_idx": 99}
                )
            ],
            "moved_too_far",
        ),
    ],
)
async def test_a_shelf_scan_that_misses_a_tray_changes_nothing(
    machine: _Machine, stale_shelf, change, reason: str
) -> None:
    await _taught(machine)
    before = machine.grid_path.read_bytes()

    with pytest.raises(ValueError, match="does not match the stored cells"):
        await _rescan_front_shelf(machine, change)

    assert machine.grid_path.read_bytes() == before
    rescan = machine.manager._snapshot.rescan
    assert (rescan.accepted, rescan.reason) == (False, reason)
    assert await _stale_count() == 12
    assert await _is_tray_out() is True


def _write_flown_tray_lines(shelves, run_dir: Path, *, step_mm: float) -> None:
    """Flown lines of seated template trays on `shelves`: a vertical seek through every hole's
    lip and face windows and one X row above the holes, as `flying_samples.jsonl` records them."""
    lip = 100.0
    records, line = [], 0
    for shelf in shelves:
        xs = sorted(float(cell.center_x_mm) for cell in shelf.cells)
        hole_y = float(shelf.cells[0].center_y_mm)
        # Trays 12.5mm narrower than the slot pitch: the face span and the pitch give one class.
        outer = min(xs[i + 1] - xs[i] for i in range(len(xs) - 1)) - 12.5
        for x in xs:
            line += 1
            for i in range(41):
                rel = i - 40.0
                depth = (
                    lip
                    if -34.0 <= rel <= -27.0
                    else lip + step_mm
                    if -24.5 <= rel <= -17.0
                    else 0.0
                )
                records.append(
                    {"label": f"fine_{line}_v_seek_flying"}
                    | {"axis": "y", "fixed_mm": x, "source": "flown"}
                    | {"position_mm": hole_y + rel, "depth_mm": depth}
                )
        for i in range(int((xs[-1] + 80.0) * 2)):
            x = i / 2.0
            face = any(13.0 <= abs(x - cx) <= outer / 2.0 for cx in xs)
            records.append(
                {"label": f"shelf_{shelf.shelf_idx}_offset_2", "axis": "x"}
                | {"fixed_mm": hole_y + 2.0, "source": "flown", "position_mm": x}
                | {"depth_mm": lip + step_mm if face else 0.0}
            )
    (run_dir / "flying_samples.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )


async def test_a_shelf_rescan_with_tray_dimensions_on_writes_width_and_length_and_saves(
    machine: _Machine,
) -> None:
    await _taught(machine)
    scan = machine.config.robot.grid.scan
    scan.tray_dimensions_enabled = True
    scan.tray_depth_write_enabled = True
    front = laser_replay.SIDES["front"]
    heights_before = {
        cell.cell_idx: cell.dimensions.height
        for cell in machine.grid().get_side(front)[0].cells
    }
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    lowest = min(
        (shelf for shelf in analysis.shelves if shelf.cells),
        key=lambda shelf: shelf.center_y_mm,
    )
    _write_flown_tray_lines([lowest], Path(analysis.metadata_path).parent, step_mm=2.5)
    _sync_patch_targets()

    await machine.manager._persist_single_shelf_result(
        machine.worker, front, analysis.model_copy(update={"shelves": [lowest]}), 0
    )

    (row,) = machine.manager._snapshot.tray_dimensions
    # A shelf run flies no scout line, so the shelf keeps its clearance.
    assert (row.shelf_idx, row.applied, row.length_mm) == (
        0,
        ["width", "length"],
        145.0,
    )
    assert row.width_mm is not None
    cells = machine.grid().get_side(front)[0].cells
    assert all(
        (cell.dimensions.width, cell.dimensions.length, cell.dimensions.height)
        == (row.width_mm, 145.0, heights_before[cell.cell_idx])
        for cell in cells
        if cell.calibration_point is not None
    )
    assert machine.robot._grid.front_module == machine.grid().front_module
    assert (Path(analysis.metadata_path).parent / "tray_dimensions.json").exists()
    machine.worker.get_status_snapshot.assert_awaited_with(force_refresh=True)


def _sizes_on(machine: _Machine) -> None:
    """Both switches on, and template trays seated 2.5mm behind the lip on every dec10 shelf."""
    scan = machine.config.robot.grid.scan
    scan.tray_dimensions_enabled = True
    scan.tray_depth_write_enabled = True
    for side_name in ("back", "front"):
        analysis = laser_replay.build_analysis(
            MACHINE, f"{side_name}_dec10", machine.tmp_path
        )
        _write_flown_tray_lines(
            [shelf for shelf in analysis.shelves if len(shelf.cells) >= 2],
            Path(analysis.metadata_path).parent,
            step_mm=2.5,
        )


def _sized(cell) -> bool:
    point = cell.calibration_point
    return point is not None and (point.x, point.y, point.z_offset) != (0.0, 0.0, 0.0)


async def test_a_full_run_with_tray_dimensions_on_commits_the_measured_sizes(
    machine: _Machine,
) -> None:
    await _taught(machine)
    before = {
        side: _cells(machine.grid(), side) for side in laser_replay.SIDES.values()
    }
    _sizes_on(machine)

    await machine.run("dec10")

    snapshot = machine.manager._snapshot
    assert (snapshot.state, snapshot.error) == ("completed", None)
    rows = snapshot.tray_dimensions
    assert {row.side for row in rows} == set(laser_replay.SIDES.values())
    assert all(row.shelf_idx >= 0 for row in rows)
    after = machine.grid()
    lengths_changed = 0
    for row in rows:
        assert "length" in row.applied, row
        cells = _cells(after, row.side)
        for (shelf_idx, cell_idx), cell in cells.items():
            if shelf_idx != row.shelf_idx or not _sized(cell):
                continue
            # A new opening has no stored size; its zero height keeps it out of the kiosk.
            old = (
                before[row.side]
                .get((shelf_idx, cell_idx), SimpleNamespace(dimensions=UNSIZED))
                .dimensions
            )
            # No scout edges in the fixture: the clearance is not measured and stays.
            assert cell.dimensions.height == old.height
            assert cell.dimensions.length == row.length_mm == 145.0
            if "width" in row.applied:
                assert cell.dimensions.width == row.width_mm
            lengths_changed += old.length != 145.0
    # The pre-ship grid stores 400mm lengths: the measured ones survived the commit.
    assert lengths_changed > 0
    assert machine.robot._grid.front_module == after.front_module
    assert machine.robot._grid.back_module == after.back_module
    machine.worker.get_status_snapshot.assert_awaited_with(force_refresh=True)


async def test_no_tray_dimensions_are_written_to_the_cherry_pickers_shelf(
    machine: _Machine,
) -> None:
    await _taught(machine)
    _sizes_on(machine)
    front = laser_replay.SIDES["front"]
    top = max(shelf.shelf_idx for shelf in machine.grid().get_side(front) if shelf.cells)
    top_before = machine.grid().get_shelf(front, top).model_dump()

    with patch(
        "openshelf_os_server.core.cherry_picker_shelf.cherry_picker_shelf", return_value=top
    ):
        await machine.run("dec10")

    rows = [row for row in machine.manager._snapshot.tray_dimensions if row.side == front]
    assert any(row.applied for row in rows)
    assert top not in {row.shelf_idx for row in rows}
    assert machine.grid().get_shelf(front, top).model_dump() == top_before


async def test_a_tray_dimensions_failure_mid_write_commits_the_calibration_with_stored_sizes(
    machine: _Machine,
) -> None:
    await _taught(machine)
    before = machine.grid()
    _sizes_on(machine)
    real_apply = apply_runner.tray_dimensions.apply_measurements

    def write_then_fail(**kwargs):
        real_apply(**kwargs)
        raise RuntimeError("tray dimensions failed after writing")

    with patch.object(
        apply_runner.tray_dimensions, "apply_measurements", write_then_fail
    ):
        await machine.run("dec10")

    snapshot = machine.manager._snapshot
    assert (snapshot.state, snapshot.error, snapshot.tray_dimensions) == (
        "completed",
        None,
        [],
    )
    after = machine.grid()
    for side in laser_replay.SIDES.values():
        for key, cell in _cells(before, side).items():
            assert _cells(after, side)[key].dimensions == cell.dimensions, key


def test_the_preflight_refuses_only_a_side_with_no_way_to_set_depth(
    machine: _Machine,
) -> None:
    scope = LaserAutoCalibrationScope(mode="all")
    scan_config = machine.config.robot.grid.scan
    _sync_patch_targets()
    machine.manager._validate_z_offset_sources(scope)
    legacy = LaserScanZOffsetModelConfig(
        intercept_mm=4.0,
        wall_depth_gain=0.1,
        reference_stage_mm=48.0,
        reference_z_place_mm=150.0,
    )

    scan_config.front_wall_depth_to_gripper_z_model = None
    with pytest.raises(ValueError, match="front module has no"):
        machine.manager._validate_z_offset_sources(scope)

    # An unlearned model pinned to another Z_EXTENSION_PLACE is what the run would fall back to.
    scan_config.front_wall_depth_to_gripper_z_model = legacy
    with pytest.raises(ValueError, match="Z_EXTENSION_PLACE"):
        machine.manager._validate_z_offset_sources(scope)

    # Shelf and cell rescans keep the stored z when a side has no model.
    scan_config.front_wall_depth_to_gripper_z_model = None
    shelf_scope = LaserAutoCalibrationScope(
        mode="shelf", side=laser_replay.SIDES["front"], shelf_idx=0
    )
    machine.manager._validate_z_offset_sources(shelf_scope)

    # A shelf rescan applies an unlearned model, so it refuses a pinned or implausible one
    # as a full run does; a cell rescan does not rewrite z and checks nothing.
    cell_scope = LaserAutoCalibrationScope(
        mode="cell", side=laser_replay.SIDES["front"], shelf_idx=0, cell_idx=0
    )
    scan_config.front_wall_depth_to_gripper_z_model = legacy
    with pytest.raises(ValueError, match="Z_EXTENSION_PLACE"):
        machine.manager._validate_z_offset_sources(shelf_scope)
    machine.manager._validate_z_offset_sources(cell_scope)

    scan_config.front_wall_depth_to_gripper_z_model = legacy.model_copy(
        update={
            "reference_z_place_mm": float(
                machine.config.robot.tool.parameters.Z_EXTENSION_PLACE
            ),
            "intercept_mm": 400.0,
        }
    )
    with pytest.raises(ValueError, match="does not fit its wall_depth_gain"):
        machine.manager._validate_z_offset_sources(shelf_scope)
    machine.manager._validate_z_offset_sources(cell_scope)


async def test_a_learned_side_starts_and_follows_after_z_place_moves(
    machine: _Machine,
) -> None:
    await _taught(machine)
    machine.config = machine.config.model_copy(deep=True)
    machine.config.robot.tool.parameters.Z_EXTENSION_PLACE += 1.0
    _sync_patch_targets()

    machine.manager._validate_z_offset_sources(LaserAutoCalibrationScope(mode="all"))
    # The same move refuses a side whose model was never learned.
    machine.config.robot.grid.scan.front_wall_depth_to_gripper_z_model.taught = None
    with pytest.raises(ValueError, match="Z_EXTENSION_PLACE"):
        machine.manager._validate_z_offset_sources(
            LaserAutoCalibrationScope(mode="all")
        )


async def test_the_grip_edge_sweep_searches_around_the_depth_constant_with_no_datum(
    machine: _Machine,
) -> None:
    await _taught(machine)
    scan_config = machine.config.robot.grid.scan
    front = laser_replay.SIDES["front"]
    model = scan_config.front_wall_depth_to_gripper_z_model
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    sample = GripEdgeSample(
        shelf_idx=0,
        cell_idx=0,
        grab_x_mm=310.0,
        grab_y_mm=35.6,
        wall_depth_mm=105.0,
        edge_z_mm=15.0,
        target_z_mm=16.0,
    )
    sweep = AsyncMock(return_value=GripEdgeResult(samples=[sample]))

    with patch.object(laser_module, "run_grip_edge_sweep", sweep):
        (
            _,
            _,
            shelf_intercepts,
            cell_z_offsets,
            gain,
        ) = await machine.manager._derive_z_model_from_grip_edge(
            machine.worker,
            front,
            analysis,
            scan_config,
            source_grid=machine.grid(),
            z_model=model,
        )

    kwargs = sweep.call_args.kwargs
    assert kwargs["intercept_mm"] == pytest.approx(
        laser_module.z_offset_model_intercept_at_stage(
            model=model, stage_extension_mm=48.0
        )
    )
    assert (cell_z_offsets, gain) == ({(0, 0): 16.0}, 1.0)
    assert shelf_intercepts[0] == (pytest.approx(35.6), pytest.approx(16.0 - 105.0))


async def _store_plate(barcode: str, shelf_idx: int, cell_idx: int) -> None:
    async with AsyncSessionLocal() as session:
        storage = StorageService(session)
        await storage.create_item(barcode=barcode, name=barcode, dimensions=None)
        await storage.add_item_location(
            barcode, StorageModuleSide.FRONT, shelf_idx, cell_idx
        )


async def _front_locations() -> list[tuple[int, int]]:
    async with AsyncSessionLocal() as session:
        rows = await session.execute(
            select(ItemLocation.shelf_idx, ItemLocation.cell_idx).where(
                ItemLocation.side == "front_module"
            )
        )
    return sorted((int(shelf_idx), int(cell_idx)) for shelf_idx, cell_idx in rows.all())


@pytest.fixture
async def front_plates(seeded_db):
    async def clear() -> None:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(ItemLocation).where(ItemLocation.side == "front_module")
            )
            await session.execute(
                delete(Item).where(Item.barcode.like("layout-plate-%"))
            )
            await session.commit()

    await clear()
    await _store_plate("layout-plate-a", 1, 1)
    await _store_plate("layout-plate-b", 6, 2)
    yield
    await clear()


BIN_BARCODE = "layout-bin-tray"


async def _bin_state() -> tuple[bool, list[str]] | None:
    """The front test bin's active flag and its members' barcodes, or None without its row."""
    from openshelf_os_server.database.models import StorageBin, StorageBinItem

    async with AsyncSessionLocal() as session:
        row = (
            await session.execute(
                select(StorageBin).where(StorageBin.barcode == BIN_BARCODE)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        members = (
            (
                await session.execute(
                    select(Item.barcode)
                    .join(StorageBinItem, StorageBinItem.item_id == Item.id)
                    .where(StorageBinItem.bin_id == row.id)
                )
            )
            .scalars()
            .all()
        )
    return bool(row.active), sorted(members)


@pytest.fixture
async def front_bin(machine: _Machine, seeded_db):
    """A multi-item bin homed at front 3:2 holding one item, in the config and the database."""
    from openshelf_os.config.settings import StorageBinSettings
    from openshelf_os_server.database.models import StorageBin, StorageBinItem

    async def clear() -> None:
        async with AsyncSessionLocal() as session:
            bin_ids = select(StorageBin.id).where(StorageBin.barcode == BIN_BARCODE)
            await session.execute(
                delete(StorageBinItem).where(StorageBinItem.bin_id.in_(bin_ids))
            )
            await session.execute(
                delete(StorageBin).where(StorageBin.barcode == BIN_BARCODE)
            )
            await session.execute(delete(Item).where(Item.barcode == "layout-bin-item"))
            await session.commit()

    await clear()
    setting = StorageBinSettings.model_validate(
        {
            "barcode": BIN_BARCODE,
            "home_location": {"side": "front_module", "shelf_idx": 3, "cell_idx": 2},
            "inner_dimensions": {"width": 80.0, "height": 60.0, "length": 300.0},
            "max_items": 4,
        }
    )
    machine.config.storage = SimpleNamespace(bins=[setting])
    async with AsyncSessionLocal() as session:
        storage = StorageService(session)
        item = await storage.create_item(
            barcode="layout-bin-item", name="layout-bin-item", dimensions=None
        )
        row = StorageBin(
            barcode=BIN_BARCODE,
            side="front_module",
            shelf_idx=3,
            cell_idx=2,
            inner_dimensions={"width": 80.0, "height": 60.0, "length": 300.0},
            max_items=4,
            status="at_home",
            active=True,
        )
        session.add(row)
        await session.flush()
        session.add(StorageBinItem(bin_id=row.id, item_id=item.id, compartment=None))
        await session.commit()
    yield
    await clear()


def _front_without_shelves(machine: _Machine, *shelves: int):
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    analysis.shelves = [
        shelf for shelf in analysis.shelves if int(shelf.shelf_idx) not in shelves
    ]
    return analysis


async def _front_only_run(machine: _Machine, analysis) -> None:
    async def run_requested_scope(worker, _scope) -> None:
        await machine.manager._persist_completed_results(
            worker,
            [_CompletedSideResult(side=laser_replay.SIDES["front"], analysis=analysis)],
        )

    with (
        patch.object(machine.manager, "_validate_requested_scope_config"),
        patch.object(machine.manager, "_run_requested_scope", run_requested_scope),
    ):
        await machine.manager.ensure_session_started(
            machine.worker,
            LaserAutoCalibrationScope(mode="side", side=laser_replay.SIDES["front"]),
        )
        await machine.manager._task


async def test_a_changed_layout_starts_the_side_empty_and_unsized(
    machine: _Machine, front_plates, front_bin, stale_shelf
) -> None:
    await _taught(machine)
    assert await _front_locations() == [(1, 1), (6, 2)]
    assert await _bin_state() == (True, ["layout-bin-item"])

    # The operator took two shelves out of the front.
    await _front_only_run(machine, _front_without_shelves(machine, 4, 5))

    snapshot = machine.manager._snapshot
    report = snapshot.change_report.sides[0]
    assert (
        snapshot.state,
        report.layout_changed,
        report.cleared_item_location_count,
        report.cleared_bin_count,
    ) == ("completed", True, 2, 1)
    assert await _front_locations() == []
    # The bin is out of the config and the database, its item released: both are restored by hand.
    assert await _bin_state() == (False, [])
    assert machine.config.storage.bins == []
    # Marks and notes belonged to cells that no longer exist.
    assert await _stale_count() == 0
    # The cleared mappings are on disk, so a reset judged by mistake can be put back by hand.
    (record,) = (machine.tmp_path / "laser_auto_calibration_debug").glob(
        "cleared-inventory-*.json"
    )
    content = json.loads(record.read_text())
    assert sorted(
        (entry["barcode"], entry["shelf_idx"], entry["cell_idx"])
        for entry in content["item_locations"]
    ) == [("layout-plate-a", 1, 1), ("layout-plate-b", 6, 2)]
    assert [
        (entry["barcode"], entry["config"]["home_location"]["cell_idx"])
        for entry in content["bins"]
    ] == [(BIN_BARCODE, 2)]
    assert [member["barcode"] for member in content["bins"][0]["members"]] == [
        "layout-bin-item"
    ]
    front = _cells(machine.grid(), laser_replay.SIDES["front"])
    assert all(
        cell.dimensions == UNSIZED and cell.item is None for cell in front.values()
    )
    assert CellStatus.OCCUPIED not in {cell.status for cell in front.values()}


async def test_the_cherry_pickers_empty_shelf_the_scan_misses_changes_no_layout_and_clears_nothing(
    machine: _Machine, front_plates, front_bin
) -> None:
    await _taught(machine)
    front = laser_replay.SIDES["front"]
    top = max(shelf.shelf_idx for shelf in machine.grid().get_side(front) if shelf.cells)
    top_before = machine.grid().get_shelf(front, top).model_dump()

    # The cherry picker's shelf (the top one) stands empty, so the scan finds no opening on it.
    with patch(
        "openshelf_os_server.core.cherry_picker_shelf.cherry_picker_shelf", return_value=top
    ):
        await _front_only_run(machine, _front_without_shelves(machine, top))

    snapshot = machine.manager._snapshot
    assert (snapshot.state, snapshot.change_report.sides[0].layout_changed) == ("completed", False)
    assert machine.grid().get_shelf(front, top).model_dump() == top_before
    assert await _front_locations() == [(1, 1), (6, 2)]
    assert await _bin_state() == (True, ["layout-bin-item"])


@pytest.mark.parametrize("recorded", [True, False])
async def test_a_changed_layout_with_records_lists_the_trays_but_leaves_them_unsized(
    machine: _Machine, recorded: bool
) -> None:
    """The commit deletes the side's records; a tray that held one must not be offered as sized."""
    await _taught(machine)
    _sizes_on(machine)
    held = frozenset({(1, 1)}) if recorded else frozenset()
    with patch.object(apply_runner, "_occupied_cells", AsyncMock(return_value=held)):
        await _front_only_run(machine, _front_without_shelves(machine, 4, 5))

    snapshot = machine.manager._snapshot
    assert snapshot.change_report.sides[0].layout_changed is True
    rows = snapshot.tray_dimensions
    assert rows
    front = _cells(machine.grid(), laser_replay.SIDES["front"])
    sized = [key for key, cell in front.items() if cell.dimensions != UNSIZED]
    if recorded:
        assert not any(row.applied for row in rows)
        assert all("unsized_cells_kept" in row.flags for row in rows)
        assert sized == []
    else:
        assert any("length" in row.applied for row in rows)
        assert sized


async def test_a_new_cell_in_an_unchanged_layout_stays_unsized_on_a_side_with_records(
    machine: _Machine,
) -> None:
    """A tray moved by hand shows up as a new cell; it may still hold the item recorded elsewhere."""
    await _taught(machine)
    _sizes_on(machine)
    front_side = laser_replay.SIDES["front"]
    grid = machine.grid()
    shelf = next(shelf for shelf in grid.get_side(front_side) if int(shelf.shelf_idx) == 3)
    new_idx = int(shelf.cells.pop().cell_idx)
    grid.save()
    stored = _cells(machine.grid(), front_side)
    sized_before = {key: cell.dimensions for key, cell in stored.items() if key[0] == 3}
    assert sized_before
    assert all(dimensions != UNSIZED and dimensions.length != 145.0 for dimensions in sized_before.values())

    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    with patch.object(apply_runner, "_occupied_cells", AsyncMock(return_value=frozenset({(1, 1)}))):
        await _front_only_run(machine, analysis)

    snapshot = machine.manager._snapshot
    assert snapshot.change_report.sides[0].layout_changed is False
    (row,) = [row for row in snapshot.tray_dimensions if row.shelf_idx == 3]
    assert "unsized_cells_kept" in row.flags and "length" in row.applied
    cells = {key: cell for key, cell in _cells(machine.grid(), front_side).items() if key[0] == 3}
    assert cells[(3, new_idx)].dimensions == UNSIZED
    assert all(cell.dimensions.length == 145.0 for key, cell in cells.items() if key[1] != new_idx)


async def test_a_failed_commit_puts_the_cleared_item_locations_and_bins_back(
    machine: _Machine, front_plates, front_bin, stale_shelf
) -> None:
    await _taught(machine)
    before = machine.grid().model_dump()

    with patch.object(
        apply_runner,
        "_install_applied_grid",
        AsyncMock(side_effect=OSError("read-only")),
    ):
        await _front_only_run(machine, _front_without_shelves(machine, 4, 5))

    assert machine.manager._snapshot.state == "failed"
    assert await _front_locations() == [(1, 1), (6, 2)]
    assert await _bin_state() == (True, ["layout-bin-item"])
    assert await _stale_count() == 12
    assert [entry.barcode for entry in machine.config.storage.bins] == [BIN_BARCODE]
    assert machine.grid().model_dump() == before


async def test_a_cancellation_after_the_clear_committed_puts_the_inventory_back(
    machine: _Machine, front_plates, front_bin
) -> None:
    """An abort landing on the clear's commit or session close leaves the deletes committed."""
    await _taught(machine)
    before = machine.grid().model_dump()
    real_clear = apply_runner._clear_side_inventory

    async def clear_then_cancel(side, bin_settings, cleared) -> None:
        await real_clear(side, bin_settings, cleared)
        assert await _front_locations() == []
        raise asyncio.CancelledError

    with patch.object(apply_runner, "_clear_side_inventory", clear_then_cancel):
        with suppress(asyncio.CancelledError):
            await _front_only_run(machine, _front_without_shelves(machine, 4, 5))

    assert await _front_locations() == [(1, 1), (6, 2)]
    assert await _bin_state() == (True, ["layout-bin-item"])
    assert [entry.barcode for entry in machine.config.storage.bins] == [BIN_BARCODE]
    assert machine.grid().model_dump() == before


async def test_one_missed_cell_keeps_the_layout_and_its_items(
    machine: _Machine, front_plates
) -> None:
    await _taught(machine)
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    shelf = next(shelf for shelf in analysis.shelves if int(shelf.shelf_idx) == 3)
    shelf.cells = shelf.cells[1:]

    await _front_only_run(machine, analysis)

    report = machine.manager._snapshot.change_report.sides[0]
    assert (report.layout_changed, report.cleared_item_location_count) == (False, 0)
    assert len(report.removed_cells) == 1
    assert await _front_locations() == [(1, 1), (6, 2)]


async def test_cells_hidden_by_an_item_or_a_bin_home_are_kept_from_the_database(
    machine: _Machine, front_plates
) -> None:
    """Runs the real occupancy and bin-home queries: the cells a scan cannot see stay, sized."""
    from openshelf_os_server.database.models import StorageBin

    await _taught(machine)
    front = laser_replay.SIDES["front"]
    sizes_before = {
        key: cell.dimensions for key, cell in _cells(machine.grid(), front).items()
    }
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    plan = await machine.manager._plan_side(machine.worker, front, analysis)
    by_grid_key = {
        grid_key: analysis_key for analysis_key, grid_key in plan.match.key_map.items()
    }
    item_key, bin_key = (6, 2), (2, 1)
    async with AsyncSessionLocal() as session:
        session.add(
            StorageBin(
                barcode="layout-bin-a",
                side="front_module",
                shelf_idx=bin_key[0],
                cell_idx=bin_key[1],
                inner_dimensions={"width": 1.0, "height": 1.0, "length": 1.0},
                max_items=1,
                status="out",
                active=True,
            )
        )
        await session.commit()
    hidden = {by_grid_key[item_key], by_grid_key[bin_key]}
    for shelf in analysis.shelves:
        shelf.cells = [
            cell
            for cell in shelf.cells
            if (int(shelf.shelf_idx), int(cell.cell_idx)) not in hidden
        ]

    try:
        with (
            patch.object(apply_runner, "_occupied_cells", real_occupied_cells),
            patch.object(apply_runner, "_kept_cells", real_kept_cells),
        ):
            await _front_only_run(machine, analysis)
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(StorageBin).where(StorageBin.barcode == "layout-bin-a")
            )
            await session.commit()

    report = machine.manager._snapshot.change_report.sides[0]
    assert (report.layout_changed, report.removed_cells) == (False, [])
    assert sorted(
        (cell.shelf_idx, cell.cell_idx) for cell in report.kept_cells
    ) == sorted([item_key, bin_key])
    after = _cells(machine.grid(), front)
    assert {
        key: cell.dimensions for key, cell in after.items() if key in sizes_before
    } == sizes_before
    assert await _front_locations() == [(1, 1), (6, 2)]


def test_the_preflight_refuses_a_missing_tool_parameter_before_any_motion(
    machine: _Machine,
) -> None:
    _sync_patch_targets()
    scope = LaserAutoCalibrationScope(mode="all")
    machine.manager._validate_tool_geometry(scope)
    del machine.config.robot.tool.parameters.ROTATION_BACK

    with pytest.raises(ValueError, match="ROTATION_BACK"):
        machine.manager._validate_tool_geometry(scope)
    # A front-only run does not read the back's rotation.
    machine.manager._validate_tool_geometry(
        LaserAutoCalibrationScope(mode="side", side=laser_replay.SIDES["front"])
    )


def test_a_side_with_no_offset_needs_its_hand_set_reference_cell_before_any_motion(
    machine: _Machine,
) -> None:
    _sync_patch_targets()
    front = laser_replay.SIDES["front"]
    scope = LaserAutoCalibrationScope(mode="all")
    # lb4a-9 as shipped: no offset learned yet, both bottom-left cells hand-set.
    machine.manager._validate_reference_cells(scope, machine.worker)

    grid = machine.grid()
    grid.front_module[0].cells[0].is_manual = False
    grid.save()
    with pytest.raises(
        ValueError, match=r"not set on the front module.*bottom-left cell \(0:0\)"
    ):
        machine.manager._validate_reference_cells(scope, machine.worker)
    # A rescan never learns the offset, so it waits for a side run.
    with pytest.raises(ValueError, match="calibrate the whole side first"):
        machine.manager._validate_reference_cells(
            LaserAutoCalibrationScope(mode="shelf", side=front, shelf_idx=2),
            machine.worker,
        )


def test_a_reference_cell_an_item_covers_is_refused_before_any_motion(
    machine: _Machine,
) -> None:
    _sync_patch_targets()
    scope = LaserAutoCalibrationScope(mode="all")
    machine.manager._validate_reference_cells(scope, machine.worker)

    grid = machine.grid()
    grid.front_module[0].cells[0].status = CellStatus.OCCUPIED
    grid.save()
    with pytest.raises(
        ValueError, match=r"front module's bottom-left cell \(0:0\) holds an item"
    ):
        machine.manager._validate_reference_cells(scope, machine.worker)


async def test_a_side_that_learned_its_offset_needs_no_reference_cell(
    machine: _Machine,
) -> None:
    await _taught(machine)
    _sync_patch_targets()
    grid = machine.grid()
    assert not any(cell.is_manual for cell in _all_cells(grid))

    machine.manager._validate_reference_cells(
        LaserAutoCalibrationScope(mode="all"), machine.worker
    )
    machine.manager._validate_reference_cells(
        LaserAutoCalibrationScope(
            mode="cell", side=laser_replay.SIDES["back"], shelf_idx=2, cell_idx=3
        ),
        machine.worker,
    )


def _sized_cell(cell_idx: int, x_mm: float, size_mm: float) -> SimpleNamespace:
    return SimpleNamespace(
        cell_idx=cell_idx,
        calibration_point=SimpleNamespace(x=x_mm, y=100.0),
        dimensions=Dimensions(width=size_mm, height=size_mm, length=size_mm),
    )


def _rescan(
    moves_mm: dict[int, float], *, drop: tuple[int, ...] = (), add: tuple[int, ...] = ()
) -> tuple[list[SimpleNamespace], list[SimpleNamespace]]:
    before = [_sized_cell(idx, 100.0 * idx, 50.0 + idx) for idx in range(5)]
    after = [
        _sized_cell(idx, 100.0 * idx + moves_mm.get(idx, 0.0), 0.0)
        for idx in range(5)
        if idx not in drop
    ] + [_sized_cell(idx, 100.0 * idx, 0.0) for idx in add]
    return before, after


def test_a_rescan_that_moves_two_cells_past_the_margin_keeps_every_size() -> None:
    before, after = _rescan({1: 12.0, 3: -12.0})

    assert _keep_rescanned_sizes(before, after, set()) is True
    assert [cell.dimensions.width for cell in after] == [50.0, 51.0, 52.0, 53.0, 54.0]


def test_a_rescan_that_disturbs_three_cells_clears_nothing_and_keeps_no_size() -> None:
    before, after = _rescan({1: 12.0, 3: -12.0}, add=(7,))

    assert _keep_rescanned_sizes(before, after, set()) is False
    assert all(cell.dimensions.width == 0.0 for cell in after)


def test_a_single_cell_rescan_of_a_moved_cell_keeps_its_size() -> None:
    before, after = _rescan({2: 15.0})

    assert _keep_rescanned_sizes(before[2:3], after[2:3], set()) is True
    assert after[2].dimensions.width == 52.0


def test_a_hidden_gone_cell_is_not_disturbed_but_an_unhidden_one_is() -> None:
    before, after = _rescan({1: 12.0, 3: -12.0}, drop=(4,))
    assert _keep_rescanned_sizes(before, after, {4}) is True
    assert [cell.dimensions.width for cell in after] == [50.0, 51.0, 52.0, 53.0]

    before, after = _rescan({1: 12.0, 3: -12.0}, drop=(4,))
    assert _keep_rescanned_sizes(before, after, set()) is False


def test_a_tray_moved_past_its_neighbour_leaves_the_displaced_cells_unsized() -> None:
    sizes = (60.0, 61.0, 80.0, 40.0)
    before = [
        _sized_cell(idx, 100.0 * (idx + 1), size) for idx, size in enumerate(sizes)
    ]
    after = [
        _sized_cell(idx, x_mm, 0.0)
        for idx, x_mm in enumerate((100.0, 200.0, 400.0, 500.0))
    ]

    assert _keep_rescanned_sizes(before, after, set()) is True
    assert [cell.dimensions.width for cell in after] == [60.0, 61.0, 0.0, 0.0]

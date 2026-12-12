"""A full-side laser apply through the server: commit, or hold for the operator's decision.

Driven with the recorded lb4a-9 runs (openshelf_os/tests/fixtures): the 2026-11-24 scans
teach the pre-ship grid, and the 2026-12-10 scans, which moved every cell by 2 to 3mm,
must stop for a decision instead of rewriting the grid in service.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openshelf_os import laser_calibration as laser_module
from openshelf_os.storage import CellStatus, StorageGrid
from openshelf_os_server.core.laser_auto_calibration import (
    LaserAutoCalibrationDecisionRefused,
    LaserAutoCalibrationManager,
    LaserAutoCalibrationScope,
    _sync_patch_targets,
    apply_runner,
)
from openshelf_os_server.core.laser_auto_calibration.models import (
    _CompletedSideResult,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "openshelf_os" / "tests"))
import laser_replay

MACHINE = "lb4a-9"
PACKAGE = "openshelf_os_server.core.laser_auto_calibration"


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
            get_status_snapshot=AsyncMock(),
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

    async def run(self, run_suffix: str) -> None:
        """One module run over the recorded scans of both sides, back first as on the machine."""
        results = [
            _CompletedSideResult(
                side=laser_replay.SIDES[side_name],
                analysis=laser_replay.build_analysis(
                    MACHINE, f"{side_name}_{run_suffix}", self.tmp_path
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

    async def decide(self, decision: str, session_id: str | None = None):
        return await self.manager.decide(
            self.worker,
            session_id or self.manager._snapshot.session_id,
            decision,
        )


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
    ):
        yield lab

    # The wrappers copy the patched names into the submodules and never restore them.
    _sync_patch_targets()


async def _taught(lab: _Machine) -> None:
    """lb4a-9 as shipped: the pre-ship grid taught from the 2026-11-24 scans."""
    await lab.run("nov24")


async def _held(lab: _Machine) -> tuple[bytes, object]:
    await _taught(lab)
    grid_bytes = lab.grid_path.read_bytes()
    config = lab.config
    await lab.run("dec10")

    return grid_bytes, config


async def test_a_run_under_thresholds_commits_at_once_and_still_publishes_its_report(
    machine: _Machine,
) -> None:
    before = machine.grid()

    await _taught(machine)

    snapshot = machine.manager._snapshot
    report = snapshot.change_report
    assert snapshot.state == "completed"
    assert (report.outcome, report.decision_required, report.offered_decisions) == (
        "applied",
        False,
        [],
    )
    assert [(side.side.value, side.mode) for side in report.sides] == [
        ("back_module", "teach"),
        ("front_module", "teach"),
    ]
    # Grid and constants are saved under one version, and the constants carry their markers.
    assert len(machine.saved_versions) == 1
    scan_config = machine.config.robot.grid.scan
    for block in (
        scan_config.front_gripper_xy_correction_mm,
        scan_config.back_gripper_xy_correction_mm,
        scan_config.front_wall_depth_to_gripper_z_model,
        scan_config.back_wall_depth_to_gripper_z_model,
    ):
        assert block.taught is not None
        assert block.taught.taught_at == machine.saved_versions[0]
    assert scan_config.front_wall_depth_to_gripper_z_model.wall_depth_gain == 1.0
    after = machine.grid()
    for side in laser_replay.SIDES.values():
        assert _cell_keys(after, side) == _cell_keys(before, side)
    machine.robot.reload_parameters.assert_called_once()
    assert machine.robot._grid.front_module == after.front_module


async def test_a_sharp_change_is_held_with_nothing_written(machine: _Machine) -> None:
    grid_bytes, config = await _held(machine)

    snapshot = machine.manager._snapshot
    report = snapshot.change_report
    assert snapshot.state == "awaiting_decision"
    assert snapshot.error is None
    assert (report.outcome, report.decision_required) == ("pending", True)
    assert report.offered_decisions == ["apply", "reteach", "discard"]
    assert [(side.mode, side.decision_required) for side in report.sides] == [
        ("follow", True),
        ("follow", True),
    ]
    assert "common_xy_shift" in report.sides[1].reasons
    assert machine.grid_path.read_bytes() == grid_bytes
    assert machine.config is config and len(machine.saved_versions) == 1
    # No motion failed: the run owes no home.
    machine.worker.set_needs_home.assert_not_called()


async def test_apply_writes_the_grid_that_follows_the_scan_and_keeps_every_cell(
    machine: _Machine,
) -> None:
    await _held(machine)
    before = machine.grid()
    config = machine.config

    snapshot = await machine.decide("apply")

    assert snapshot.state == "completed"
    assert snapshot.change_report.outcome == "applied"
    after = machine.grid()
    for side in laser_replay.SIDES.values():
        old = _cells(before, side)
        new = _cells(after, side)
        assert set(old) <= set(new)
        for key, cell in old.items():
            assert new[key].dimensions == cell.dimensions, key
            if cell.status in (CellStatus.DISABLED, CellStatus.MAINTENANCE):
                assert new[key].status == cell.status, key
    front = _cells(after, laser_replay.SIDES["front"])
    assert (front[(7, 0)].status, front[(7, 1)].status) == (
        CellStatus.MAINTENANCE,
        CellStatus.MAINTENANCE,
    )
    assert front[(7, 6)].status == CellStatus.DISABLED
    # Follow mode changes no constant, so the taught markers stay as they were.
    assert (
        machine.config.robot.grid.scan.model_dump()
        == config.robot.grid.scan.model_dump()
    )

    # The scan replaced both hand-set datums; the taught sides start without one.
    assert not any(
        cell.is_manual
        for side in laser_replay.SIDES.values()
        for cell in _cells(after, side).values()
    )
    machine.robot._grid = after
    scope = LaserAutoCalibrationScope(mode="all")
    machine.manager._validate_reference_datum_cells(scope, machine.worker)
    machine.manager._validate_z_offset_sources(scope, machine.worker)

    # An untaught side still needs its hand-set datum before anything moves.
    machine.config = machine.config.model_copy(deep=True)
    machine.config.robot.grid.scan.front_gripper_xy_correction_mm.taught = None
    with pytest.raises(ValueError, match=r"front module's bottom-left cell"):
        machine.manager._validate_reference_datum_cells(scope, machine.worker)


async def test_discard_writes_nothing_and_ends_the_held_run(machine: _Machine) -> None:
    grid_bytes, config = await _held(machine)

    snapshot = await machine.decide("discard")

    assert snapshot.state == "cancelled"
    assert snapshot.change_report.outcome == "discarded"
    assert machine.grid_path.read_bytes() == grid_bytes
    assert machine.config is config
    with pytest.raises(LaserAutoCalibrationDecisionRefused) as refused:
        await machine.decide("apply")
    assert refused.value.code == "laser_calibration_decision_not_pending"


async def test_a_grid_edited_since_the_run_refuses_the_held_result(
    machine: _Machine,
) -> None:
    await _held(machine)
    edited = machine.grid()
    edited.front_module[3].cells[2].status = CellStatus.MAINTENANCE
    edited.save()
    edited_bytes = machine.grid_path.read_bytes()

    for decision, session_id, code in (
        ("apply", "another-session", "laser_calibration_decision_session_mismatch"),
        ("apply", None, "laser_calibration_grid_changed"),
        ("reteach", None, "laser_calibration_grid_changed"),
    ):
        with pytest.raises(LaserAutoCalibrationDecisionRefused) as refused:
            await machine.decide(decision, session_id)
        assert refused.value.code == code

    assert machine.grid_path.read_bytes() == edited_bytes
    assert len(machine.saved_versions) == 1
    assert (await machine.decide("discard")).state == "cancelled"


@pytest.mark.parametrize("failing_step", ["config_save", "grid_install"])
async def test_a_decision_whose_commit_fails_restores_the_grid_and_owes_no_home(
    machine: _Machine, failing_step: str
) -> None:
    _, config = await _held(machine)
    before = machine.grid().model_dump()
    failure = OSError("storage is read-only")
    install = AsyncMock(side_effect=failure if failing_step == "grid_install" else None)

    if failing_step == "config_save":
        machine.save_error = failure

    # The install runs after both files are saved: failing there must still restore them.
    with (
        patch.object(apply_runner, "_install_applied_grid", install),
        pytest.raises(OSError),
    ):
        await machine.decide("apply")

    assert machine.manager._snapshot.state == "failed"
    assert machine.grid().model_dump() == before
    assert machine.config is config
    # The robot keeps the grid it had; nothing moved, so no home is owed.
    assert machine.robot._grid.model_dump() == before
    machine.worker.set_needs_home.assert_not_called()


async def test_a_cell_rescan_on_a_taught_side_applies_its_constants_without_rewriting_them(
    machine: _Machine,
) -> None:
    await _taught(machine)
    config = machine.config
    front = laser_replay.SIDES["front"]
    machine.manager._snapshot.requested_scope = LaserAutoCalibrationScope(
        mode="cell", side=front, shelf_idx=0, cell_idx=0
    )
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

    # The datum's own rescan used to re-derive the correction from it and save it.
    rescan.assert_called_once()
    assert rescan.call_args.kwargs["scan_config"] is config.robot.grid.scan
    assert machine.config is config and len(machine.saved_versions) == 1


async def test_a_shelf_rescan_on_a_taught_side_stores_z_past_reach_at_the_limit(
    machine: _Machine,
) -> None:
    await _taught(machine)
    front = laser_replay.SIDES["front"]
    machine.manager._snapshot.requested_scope = LaserAutoCalibrationScope(
        mode="shelf", side=front, shelf_idx=0
    )
    analysis = laser_replay.build_analysis(MACHINE, "front_dec10", machine.tmp_path)
    lowest = min(
        (shelf for shelf in analysis.shelves if shelf.cells),
        key=lambda shelf: shelf.center_y_mm,
    )
    _sync_patch_targets()

    await machine.manager._persist_single_shelf_result(
        machine.worker, front, analysis.model_copy(update={"shelves": [lowest]}), 0
    )

    # lb4a-9 front shelf 0 after transport: three cells' faces put their z 0.1-2.1mm past the
    # 18.5mm reach, which the z motor would clamp silently on every pick.
    cells = {cell.cell_idx: cell for cell in machine.grid().get_side(front)[0].cells}
    for cell_idx in (1, 2, 3):
        assert cells[cell_idx].calibration_point.z_offset == pytest.approx(18.5)
        assert cells[
            cell_idx
        ].calibration_point.z_captured_at_stage_mm == pytest.approx(48.0)
    assert cells[4].calibration_point.z_offset < 18.5


async def test_reteach_keeps_the_grid_and_moves_the_constants(
    machine: _Machine,
) -> None:
    await _held(machine)
    before = machine.grid()

    snapshot = await machine.decide("reteach")

    assert snapshot.state == "completed"
    assert snapshot.change_report.outcome == "retaught"
    scan_config = machine.config.robot.grid.scan
    for name, constants in (
        ("front", (7.594, -1.48)),
        ("back", (-107.144, -2.714)),
    ):
        correction = getattr(scan_config, f"{name}_gripper_xy_correction_mm")
        assert (correction.x_mm, correction.y_mm) == pytest.approx(constants, abs=0.01)
        assert correction.taught.taught_at == machine.saved_versions[-1]
        side = laser_replay.SIDES[name]
        old = _cells(before, side)
        new = _cells(machine.grid(), side)
        # The grid stays where it is, within the scatter of its cells about the consensus.
        for axis in ("x", "y"):
            moves = [
                abs(
                    getattr(new[key].calibration_point, axis)
                    - getattr(cell.calibration_point, axis)
                )
                for key, cell in old.items()
                if cell.is_manual is False
            ]
            assert median(moves) <= laser_module.CONSENSUS_MAX_MAD_MM, (name, axis)
            assert max(moves) < 10.0, (name, axis)


def _cells(grid: StorageGrid, side) -> dict:
    return {
        (shelf.shelf_idx, cell.cell_idx): cell
        for shelf in grid.get_side(side)
        for cell in shelf.cells
    }


def _cell_keys(grid: StorageGrid, side) -> set:
    return set(_cells(grid, side))

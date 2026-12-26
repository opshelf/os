"""place_retract_stage_hold_mm: after a shelf place the stage starts down only once z has left the
cell that far, judged on z's cached position. Off (0) by default, where z and stage start
together as before. Tests whether the stage dropping 5 mm while z is out only 2.6 mm drags the
tray out of its cell (lb4a-9, 2026-12-13)."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openshelf_os.common import AxisCoordinate
from openshelf_os.config.models import Tool as ToolConfig
from openshelf_os.config_migrations.runner import migrate_config
from openshelf_os.exceptions import MovementError
from openshelf_os.tool import Tool
from pydantic import ValidationError

FIXTURES = Path(__file__).parent / "fixtures"


class Axis:
    """An axis that travels `mm_per_step` every 10 ms, caching its position like a motor's wait
    loop does; `fail_at` raises once it has travelled that far."""

    _is_homed = True

    def __init__(self, name, events, position, mm_per_step, fail_at=None):
        self.name = name
        self.events = events
        self._cur_pos = position
        self.mm_per_step = mm_per_step
        self.fail_at = fail_at
        self.peer: Axis | None = None

    async def move_to_position(self, target, **_kwargs):
        start = self._cur_pos
        peer = None if self.peer is None else self.peer._cur_pos
        self.events.append((self.name, "start", peer))
        while abs(self._cur_pos - target) > 1e-9:
            if self.fail_at is not None and abs(start - self._cur_pos) >= self.fail_at:
                self.events.append((self.name, "failed", None))
                raise RuntimeError(f"{self.name} stalled")
            await asyncio.sleep(0.01)
            step = min(self.mm_per_step, abs(target - self._cur_pos))
            self._cur_pos += step if target > self._cur_pos else -step
        self.events.append((self.name, "end", None))

    async def get_position(self, **_kwargs):
        return self._cur_pos

    async def clear_alarm(self):
        pass

    async def home(self):
        self.events.append((self.name, "home", None))
        self._cur_pos = 0.0

    async def idle(self):
        pass


def retract_tool(events, *, z_start=171.0, z_fail_at=None, hold=0.0) -> Tool:
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_place_retract_stage_hold")
    tool._mg = Axis("z", events, z_start, 2.0, fail_at=z_fail_at)
    tool._ms = Axis("stage", events, 46.0, 5.0)
    tool._ms.peer = tool._mg
    tool._params = SimpleNamespace(
        parameters=SimpleNamespace(Z_MOVE_RPM=800, Z_MOVE_ACCEL=1200),
        gripper=SimpleNamespace(enabled=False),
        place_retract_stage_hold_mm=hold,
    )
    tool._gs = SimpleNamespace(holding=False)
    tool._handle_fault = AsyncMock()
    tool._clear_tray_latch = lambda: None
    tool.may_hold_tray = AsyncMock(return_value=False)
    return tool


def stage_start(events):
    ((_, _, z_at_stage_start),) = [e for e in events if e[:2] == ("stage", "start")]
    return z_at_stage_start


def test_the_hold_is_off_by_default_and_bounded():
    config, _ = migrate_config(json.loads((FIXTURES / "lb4a-4-config.json").read_text()))
    tool = config["robot"]["tool"]

    assert ToolConfig.model_validate(tool).place_retract_stage_hold_mm == 0.0
    held = {**tool, "place_retract_stage_hold_mm": 15}
    assert ToolConfig.model_validate(held).place_retract_stage_hold_mm == 15.0
    for bad in (-1.0, 50.5):
        with pytest.raises(ValidationError, match="place_retract_stage_hold_mm"):
            ToolConfig.model_validate({**tool, "place_retract_stage_hold_mm": bad})


@pytest.mark.asyncio
async def test_without_a_hold_z_and_the_stage_start_together():
    events = []
    await retract_tool(events).retract_empty()

    assert events[:2] == [("z", "start", None), ("stage", "start", 171.0)]


@pytest.mark.asyncio
async def test_with_a_hold_the_stage_waits_until_z_is_that_far_out():
    events = []
    await retract_tool(events).retract_empty(stage_hold_mm=15.0)

    # z moves 2 mm per step: 16 mm out is the first cached position past 15.
    assert stage_start(events) == 155.0
    assert {e[:2] for e in events} >= {("z", "end"), ("stage", "end")}


@pytest.mark.asyncio
async def test_a_z_that_finishes_short_of_the_hold_still_lets_the_stage_retract():
    events = []
    await retract_tool(events, z_start=9.0).retract_empty(stage_hold_mm=15.0)

    assert events.index(("z", "end", None)) < events.index(("stage", "start", 1.0))
    assert ("stage", "end", None) in events


@pytest.mark.asyncio
async def test_a_z_that_fails_before_the_hold_leaves_the_stage_where_it_is():
    events = []
    tool = retract_tool(events, z_fail_at=4.0)
    tool.may_hold_tray = AsyncMock(return_value=True)

    with pytest.raises(MovementError, match="z stalled"):
        await tool.retract_empty(stage_hold_mm=15.0)

    assert [e[:2] for e in events] == [("z", "start"), ("z", "failed")]
    assert tool._ms._cur_pos == 46.0


@pytest.mark.asyncio
async def test_a_z_recovered_by_its_home_then_lets_the_stage_retract():
    events = []
    tool = retract_tool(events, z_fail_at=4.0)

    await tool.retract_empty(stage_hold_mm=15.0)

    assert [e[:2] for e in events][:4] == [
        ("z", "start"),
        ("z", "failed"),
        ("z", "home"),
        ("stage", "start"),
    ]


@pytest.mark.asyncio
async def test_the_ensure_retracted_path_keeps_retracting_together():
    events = []
    tool = retract_tool(events, hold=15.0)

    await tool.retract_empty()

    assert stage_start(events) == 171.0


async def placed(monkeypatch, tool: Tool) -> dict:
    import hardware.motors.motion_log

    records = []
    monkeypatch.setattr(hardware.motors.motion_log, "ENABLED", True)
    monkeypatch.setattr(
        hardware.motors.motion_log,
        "MOTION_LOG",
        SimpleNamespace(write=lambda kind, **fields: records.append(fields)),
    )
    tool.is_grip_detection_enabled = False
    tool._gs = SimpleNamespace(read_state=AsyncMock(), close=AsyncMock(), holding=False)
    for name in ("_rotate_before_move", "move", "rotate_to_position", "extend"):
        setattr(tool, name, AsyncMock())

    await tool.place(AxisCoordinate(10.0, 400.0, 1, 0.0))

    (retracted,) = [r for r in records if r["lbl"] == "place retracted"]
    return retracted


@pytest.mark.parametrize("hold", [0.0, 12.0])
@pytest.mark.asyncio
async def test_a_place_records_the_hold_it_applied_and_when_the_stage_started(
    hold, monkeypatch
):
    events = []
    retracted = await placed(monkeypatch, retract_tool(events, hold=hold))

    assert retracted["sh"] == hold
    assert stage_start(events) == (171.0 if hold == 0 else 159.0)
    assert retracted["ret0"] <= retracted["ss"] <= retracted["ret1"]
    if hold > 0:
        assert retracted["ss"] - retracted["ret0"] >= 0.05


@pytest.mark.asyncio
async def test_a_hold_that_falls_back_to_starting_together_records_no_hold(monkeypatch):
    """z's cached position unknown (invalidated, faulted): the stage starts with z, the control
    behaviour, and the record must not count it in the hold arm."""
    events = []
    tool = retract_tool(events, hold=15.0)
    tool._mg._cur_pos = None
    tool._move_axis_to_retracted_position = AsyncMock()

    retracted = await placed(monkeypatch, tool)

    assert retracted["sh"] == 0.0
    assert retracted["ret0"] <= retracted["ss"] <= retracted["ret1"]


@pytest.mark.asyncio
async def test_a_hold_whose_z_fails_records_no_stage_start():
    events = []
    tool = retract_tool(events, z_fail_at=4.0)
    tool.may_hold_tray = AsyncMock(return_value=True)
    trace: dict = {}

    with pytest.raises(MovementError, match="z stalled"):
        await tool.retract_empty(stage_hold_mm=15.0, trace=trace)

    assert trace == {"sh": 15.0}

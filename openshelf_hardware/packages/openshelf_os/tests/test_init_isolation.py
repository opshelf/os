from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openshelf_os.exceptions import MotorError
from openshelf_os.tool import Tool


def _make_tool() -> Tool:
    tool = Tool.__new__(Tool)
    tool._logger = logging.getLogger("test_init_isolation")
    tool._init_reporter = None
    tool._mx = AsyncMock()
    tool._mx._is_homed = False
    tool._mx._is_home_provisional = False
    tool._my = AsyncMock()
    tool._mg = AsyncMock()
    tool._ms = AsyncMock()
    tool._mr = None
    return tool


def _record_home_order(tool: Tool) -> list[str]:
    events: list[str] = []
    tool._mg.home.side_effect = lambda **_: events.append("z_axis")
    tool._ms.home.side_effect = lambda **_: events.append("stage")

    def home_x(provisional: bool = False) -> None:
        events.append("x_axis")
        tool._mx._is_homed = True
        tool._mx._is_home_provisional = provisional

    tool._mx.home.side_effect = home_x
    tool._my.home.side_effect = lambda **_: events.append("y_axis")
    tool._home_rotate_sequence = AsyncMock(side_effect=lambda: events.append("rotate"))
    return events


@pytest.mark.asyncio
async def test_tool_only_home_leaves_the_gantry_where_it_is():
    """A reset after a gripper feedback fault re-zeroes the tool without moving the gantry."""
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._emit_init = lambda *args, **kwargs: None
    events = _record_home_order(tool)

    await tool.home(axes=["z_axis", "stage", "rotate"])

    assert events == ["z_axis", "stage", "rotate"]


@pytest.mark.asyncio
async def test_home_all_rehomes_an_already_homed_x_provisionally_before_rotate():
    """An emergency stop can leave _is_homed True with stale coordinates; the clearance move needs a fresh X home."""
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._mx._is_homed = True
    tool._rotation_off_x_pose = AsyncMock(return_value=None)
    events = _record_home_order(tool)

    await tool.home()

    assert events == ["z_axis", "stage", "x_axis", "rotate", "y_axis"]
    tool._mx.home.assert_awaited_once_with(provisional=True)


@pytest.mark.asyncio
async def test_home_turns_an_off_pose_rotate_straight_before_rehoming_the_homed_x():
    """After an aborted calibration the X guard refuses a homed X while rotate is ~6 deg off its pose."""
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._mx._is_homed = True
    tool._rotation_off_x_pose = AsyncMock(return_value=6.0)
    events = _record_home_order(tool)
    tool.rotate_to_home_orientation = AsyncMock(side_effect=lambda: events.append("straighten"))

    await tool.home()

    assert events == ["z_axis", "stage", "straighten", "x_axis", "rotate", "y_axis"]


@pytest.mark.asyncio
async def test_isolated_home_keeps_the_provisional_x_home_when_rotate_fails():
    """With the tool angle still unknown a second X home could false-home on the same upright."""
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._emit_init = lambda *args, **kwargs: None
    events = _record_home_order(tool)
    tool._home_rotate_sequence = AsyncMock(side_effect=RuntimeError("rotate fault"))

    await tool.home(isolate=True)

    assert events == ["z_axis", "stage", "x_axis", "y_axis"]
    tool._mx.home.assert_awaited_once_with(provisional=True)
    assert tool._mx._is_home_provisional is True


@pytest.mark.asyncio
async def test_isolated_home_keeps_the_provisional_x_home_when_rotate_dependency_fails():
    tool = _make_tool()
    tool._mr = AsyncMock()
    emitted: list[tuple] = []
    tool._emit_init = lambda *args, **kwargs: emitted.append((*args, kwargs.get("code")))
    events = _record_home_order(tool)
    tool._ms.home.side_effect = RuntimeError("stage fault")

    await tool.home(isolate=True)

    assert "rotate" not in events
    # Y would travel past a stage that may still be extended.
    assert events == ["z_axis", "x_axis"]
    assert ("y_axis", "failed", "home", "z_stage_home_required") in emitted
    assert tool._mx.home.await_count == 1


@pytest.mark.asyncio
async def test_isolated_home_skips_y_when_z_fails_to_configure():
    tool = _make_tool()
    emitted: list[tuple] = []
    tool._emit_init = lambda *args, **kwargs: emitted.append((*args, kwargs.get("code")))
    events = _record_home_order(tool)

    await tool.home(isolate=True, failed_config_motors=[tool._mg])

    assert events == ["stage", "x_axis"]
    assert ("y_axis", "failed", "home", "z_stage_home_required") in emitted


@pytest.mark.asyncio
async def test_isolated_home_skips_y_when_rotate_fail_leaves_stage_unhomed():
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._mr.home.side_effect = MotorError("rotate fault")
    tool._ms._params = SimpleNamespace(rotation_safe_stage_extension_enabled=True)
    tool.ensure_safe_rotation_x_position = AsyncMock(return_value=None)
    tool.restore_safe_rotation_x_position = AsyncMock()
    tool.ensure_safe_rotation_stage_extension = AsyncMock(return_value=True)
    tool._assert_rotation_clearance = AsyncMock()
    emitted: list[tuple] = []
    tool._emit_init = lambda *args, **kwargs: emitted.append((*args, kwargs.get("code")))
    events: list[str] = []
    tool._mg.home.side_effect = lambda **_: events.append("z_axis")
    def home_x(provisional: bool = False) -> None:
        events.append("x_axis")
        tool._mx._is_homed = True
        tool._mx._is_home_provisional = provisional

    tool._mx.home.side_effect = home_x
    tool._my.home.side_effect = lambda **_: events.append("y_axis")

    stage_calls = 0

    async def stage_home(**_):
        nonlocal stage_calls
        stage_calls += 1
        if stage_calls == 1:
            events.append("stage")
            tool._ms._is_homed = True
            return
        tool._ms._is_homed = False
        raise MotorError("stage retract fault")

    tool._ms.home.side_effect = stage_home

    await tool.home(isolate=True)

    assert events == ["z_axis", "stage", "x_axis"]
    assert ("stage", "failed", "home", "homing_failed") in emitted
    assert ("y_axis", "failed", "home", "z_stage_home_required") in emitted


@pytest.mark.asyncio
async def test_isolated_home_skips_rotate_when_x_home_fails():
    tool = _make_tool()
    tool._mr = AsyncMock()
    tool._emit_init = lambda *args, **kwargs: None
    events = _record_home_order(tool)
    tool._mx.home.side_effect = RuntimeError("x fault")

    await tool.home(isolate=True)

    assert "rotate" not in events
    assert events == ["z_axis", "stage", "y_axis"]
    assert tool._mx.home.await_count == 1


@pytest.mark.asyncio
async def test_failed_configure_leaves_no_sibling_writing_registers():
    """With isolate=False the worker homes right after a failed configure; a still-running sibling would interleave register writes with the home sequence."""
    tool = _make_tool()
    tool._params = SimpleNamespace(gripper=SimpleNamespace(enabled=False))
    tool._laser = None
    tool._handle_fault = AsyncMock()
    writes: list[str] = []

    async def slow_configure() -> None:
        await asyncio.sleep(0.01)
        writes.append("x_path0")
        await asyncio.sleep(0.01)
        writes.append("x_velocity")

    tool._my.configure.side_effect = MotorError("y drive offline")
    tool._mx.configure.side_effect = slow_configure

    with pytest.raises(MotorError):
        await tool.configure(isolate=False, home_on_init=False)
    after_raise = list(writes)
    await asyncio.sleep(0.05)

    assert after_raise == ["x_path0", "x_velocity"]
    assert writes == after_raise


def _real_y_motor(tool: Tool, emitted: list[tuple]):
    from hardware.motors.motor import Motor

    y = Motor(AsyncMock(), SimpleNamespace(
        motor_id=2, motor_name="y_axis", lim=1000.0, home_rpm=100, ret_rpm=200, rpm=300,
        accel=100, Ip=60, dr=0, mpr=80.0, phys_at_zero=0.0, phys_at_max=1000.0,
        status_reg=0x1003, status_fault_bit=0, status_complete_bit=5, ppr=10000,
        max_following_error=4000,
    ))
    y._on_init_progress = lambda phase, detail, reason, code, params: emitted.append(
        ("y_axis", phase, detail, code)
    )
    y.set_motion_guard(tool.assert_y_axis_clearance)
    tool._my = y
    return y


def _retracted_tool_axes(tool: Tool) -> None:
    tool._params = SimpleNamespace(parameters=SimpleNamespace(
        Z_RETRACT_POSITION_MM=1.0, STAGE_RETRACT_POSITION_MM=3.0,
        ROTATION_Z_MAX_EXTENSION_MM=5.0, ROTATION_STAGE_MAX_EXTENSION_MM=5.0,
    ))
    for motor in (tool._mg, tool._ms):
        motor._is_homed = True
        motor.get_position = AsyncMock(return_value=1.0)


@pytest.mark.asyncio
async def test_isolated_home_reports_y_failed_when_its_guard_cannot_read_the_stage():
    """The guard raises before Motor.home reports anything; without a failed event startup reads Y as ready."""
    from hardware.exceptions import MotorError as HardwareMotorError

    tool = _make_tool()
    emitted: list[tuple] = []
    tool._emit_init = lambda *args, **kwargs: emitted.append((*args, kwargs.get("code")))
    _retracted_tool_axes(tool)
    tool._ms.get_position.side_effect = HardwareMotorError("Garbage position from motor 4 persists after retry")
    y = _real_y_motor(tool, emitted)

    await tool.home(isolate=True)

    assert [event for event in emitted if event[0] == "y_axis"] == [("y_axis", "failed", "home", "homing_failed")]
    assert y.is_homed() is False


@pytest.mark.asyncio
async def test_isolated_home_keeps_the_failure_code_motor_home_already_reported():
    from hardware.exceptions import MotorSafetyStopError

    tool = _make_tool()
    emitted: list[tuple] = []
    tool._emit_init = lambda *args, **kwargs: emitted.append((*args, kwargs.get("code")))
    _retracted_tool_axes(tool)
    y = _real_y_motor(tool, emitted)
    y._retry_failed_trial_restore = AsyncMock()
    y._restore_after_home = AsyncMock()
    y.clear_alarm = AsyncMock(side_effect=MotorSafetyStopError("light curtain"))

    await tool.home(isolate=True, axes=["y_axis"])

    assert [event for event in emitted if event[0] == "y_axis"] == [
        ("y_axis", "homing", "", None),
        ("y_axis", "failed", "home", "homing_safety_stopped"),
    ]

    # The next home starts clean: a guard read failure then is reported, not taken as already reported.
    tool._mg.get_position.side_effect = MotorError("bus read failed")
    emitted.clear()
    await tool.home(isolate=True, axes=["y_axis"])

    assert emitted == [("y_axis", "failed", "home", "homing_failed")]

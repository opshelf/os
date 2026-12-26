"""Grip records: written at every tool-level gripper check, before a failed check propagates, and
never able to change a verdict or fail motion."""

import asyncio
import functools
import itertools
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import hardware.motors.motion_log
import pytest
from hardware.exceptions import ModbusError
from hardware.motors.motor import Motor
from hardware.motors.servo import GripState, Servo
from openshelf_os import grip_telemetry
from openshelf_os.common import AxisCoordinate
from openshelf_os.correlation import correlation_id_var
from openshelf_os.exceptions import (
    GRIP_DROPPED_CODE,
    GRIP_IO_BOX_FAILED_CODE,
    GRIP_RELEASE_FAILED_CODE,
    TRAY_LEFT_ON_TOOL_CODE,
    GripperError,
    GripVerificationError,
)
from openshelf_os.grip_telemetry import GripEvent
from openshelf_os.robot.core import Robot
from openshelf_os.tool import Tool

GRIPPER, X, Z = 9, 5, 30
MOVING, INNER, INNER_DROPPED, NONE, NONE_DROPPED = 0x39, 0x71, 0x73, 0xF1, 0xF3
COMMANDS = {0x080B: "open", 0x090B: "close", 0x0A0B: "safe_open"}
CONTEXT = {
    "command": "retrieve_item",
    "phase": "io_place.pick_from_shelf",
    "target_cell": {"side": "back_module", "shelf_idx": 3, "cell_idx": 0},
    "target_coordinate": {"x": 10.68, "y": 400.0, "s": 1, "z_offset": 11.385},
}


class Capture:
    """MOTION_LOG stand-in; every record must be plain JSON."""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def write(self, kind: str, **fields) -> None:
        record = {"kind": kind, **{k: v for k, v in fields.items() if v is not None}}
        json.dumps(record)
        self.records.append(record)

    def grip(self, label: str) -> list[dict]:
        return [r for r in self.records if r["kind"] == "grip" and r["lbl"] == label]


@pytest.fixture(autouse=True)
def telemetry_enabled(monkeypatch) -> None:
    monkeypatch.setattr(hardware.motors.motion_log, "ENABLED", True)


@pytest.fixture
def motion_log(monkeypatch) -> Capture:
    capture = Capture()
    monkeypatch.setattr(hardware.motors.motion_log, "MOTION_LOG", capture)
    return capture


def words(value: int) -> tuple[int, int]:
    value &= 0xFFFFFFFF
    return value >> 16, value & 0xFFFF


class ToolBus:
    """Gripper (unit 9) answering per finger command from a script, x (5) and z (30) answering
    their 0x1012 profile/feedback block and 0x602C position. The fingers push z back 0.8 mm and
    x 0.04 mm when they open."""

    def __init__(self, scripts: dict[str, list[tuple[int, int, int]]]) -> None:
        self.scripts = {name: list(states) for name, states in scripts.items()}
        self.command = "idle"
        self.reads: list[tuple[int, int, dict]] = []
        self.dead_units: set[int] = set()
        self.registers: dict[tuple[int, int], int] = {}
        self._drive(X, 40.0, profile_mm=500.0, feedback_mm=500.0, position_mm=500.0)
        self._drive(Z, 16.0, profile_mm=171.0, feedback_mm=171.0, position_mm=172.0)

    def _drive(self, unit, mpr, *, profile_mm, feedback_mm, position_mm) -> None:
        values = (round(profile_mm / mpr * 10000), round(feedback_mm / mpr * 4000))
        for offset, value in enumerate(values):
            high, low = words(value)
            self.registers[(unit, 0x1012 + 2 * offset)] = high
            self.registers[(unit, 0x1013 + 2 * offset)] = low
        high, low = words(round(position_mm / mpr * 10000))
        self.registers[(unit, 0x602C)], self.registers[(unit, 0x602D)] = high, low

    def is_unit_busy(self, _unit) -> bool:
        return False

    async def write_single_register(self, unit, address, value, **_kwargs) -> None:
        if unit == GRIPPER and address == 0x3E8:
            self.command = COMMANDS[value]
            if self.command == "open":
                self._drive(
                    X, 40.0, profile_mm=500.0, feedback_mm=500.04, position_mm=500.04
                )
                self._drive(
                    Z, 16.0, profile_mm=171.0, feedback_mm=170.2, position_mm=171.2
                )

    async def read_holding_register_block(self, unit, address, count=1, **kwargs):
        self.reads.append((unit, address, kwargs))
        if unit in self.dead_units:
            raise ModbusError("no response")
        if unit == GRIPPER:
            script = self.scripts[self.command]
            status, position, current = script.pop(0) if len(script) > 1 else script[0]
            return status, position << 8, current << 8
        return tuple(self.registers.get((unit, address + i), 0) for i in range(count))

    def drive_reads(self) -> list[tuple[int, int]]:
        return [(unit, address) for unit, address, _ in self.reads if unit in (X, Z)]


def drive_params(motor_id: int, name: str, mpr: float, lim: float) -> SimpleNamespace:
    return SimpleNamespace(
        motor_id=motor_id,
        motor_name=name,
        lim=lim,
        mpr=mpr,
        ppr=10000,
        encoder_resolution_cpr=4000,
        rpm=300,
        accel=100,
        home_rpm=100,
        Ip=16,
        dr=0,
        physical_to_logical=lambda physical: physical,
    )


def build_tool(bus: ToolBus) -> Tool:
    tool = Tool.__new__(Tool)
    tool.is_grip_detection_enabled = True
    tool._gs = Servo(bus, {"open_position": 0x0A})
    tool._gs._configured = True
    tool._mx = Motor(bus, drive_params(X, "x_axis", 40.0, 1000.0))
    tool._mx._cur_pos = 500.0
    tool._mg = Motor(bus, drive_params(Z, "z_axis", 16.0, 200.0))
    tool._mg._cur_pos = 172.0
    tool._my = SimpleNamespace(_cur_pos=400.0)
    tool._ms = SimpleNamespace(_cur_pos=46.0, _move_target_position=46.0)
    tool._mr = None
    tool._params = SimpleNamespace(
        parameters=SimpleNamespace(
            Z_EXTENSION_PICK=161.5,
            Z_EXTENSION_PLACE=160.5,
            STAGE_EXTENSION_SHELF_FRONT=44.0,
            STAGE_EXTENSION_SHELF_BACK=46.0,
        )
    )
    tool._phase_provider = lambda: CONTEXT["phase"]
    tool._operation_context_provider = lambda: dict(CONTEXT)
    for name in (
        "_rotate_before_move",
        "move",
        "rotate_to_position",
        "extend_empty",
        "extend",
        "retract_empty",
        "_handle_fault",
    ):
        setattr(tool, name, AsyncMock())

    async def retract(**_kwargs):
        tool._mg._move_triggered_at = time.monotonic()
        for z in (120.0, 60.0, 1.0):
            tool._mg._cur_pos = z
            await asyncio.sleep(0.12)

    tool.retract = AsyncMock(side_effect=retract)
    return tool


COORD = AxisCoordinate(10.68, 400.0, 1, 11.385)
SAFE_OPEN = [(MOVING, 0x80, 0x10), (NONE, 0xC0, 0x05)]
CONTACT = [(MOVING, 0x90, 0x30), (MOVING, 0x40, 0x32), (INNER, 0x24, 0x32)]


@pytest.mark.asyncio
async def test_a_tray_that_reseats_on_retract_passes_with_a_warning_and_both_records_are_written(
    motion_log, caplog
):
    # lb4a-9 B:3:0: contact at 0x24, then drop=1 at the normal 0x13 once the tray squared up.
    bus = ToolBus(
        {
            "safe_open": SAFE_OPEN,
            "open": [*CONTACT, (INNER, 0x24, 0x32), (INNER_DROPPED, 0x13, 0x32)],
        }
    )
    tool = build_tool(bus)
    token = correlation_id_var.set("cid-1")
    try:
        with caplog.at_level(logging.WARNING, logger="openshelf_os.tool"):
            await tool.pick(COORD)
    finally:
        correlation_id_var.reset(token)

    tool._handle_fault.assert_not_awaited()
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.getMessage().startswith(
        "grip re-seated on retract: obj=INNER drop=1"
    )
    assert warning.phase == "retract" and "pos=0x13" in warning.grip_state
    (grip,) = motion_log.grip("pick grip")
    assert "reseated" not in grip
    assert grip["ok"] is True and grip["chk"] == "grip" and grip["op"] == "pick"
    assert (grip["obj"], grip["pos"], grip["cu"], grip["drop"]) == (
        "INNER",
        0x24,
        0x32,
        0,
    )
    assert (
        grip["cmd"] == "open"
        and grip["p_on"] == 0x24
        and grip["cu_max"] == 0x32
        and len(grip["tr"]) == 3
    )
    assert grip["so_p_end"] == 0xC0 and grip["so_stale"] == 0
    assert (
        grip["fe_z0"] == 0.0
        and grip["fe_z1"] == 0.8
        and grip["dfb_z"] == -0.8
        and grip["dz"] == -0.8
    )
    assert grip["fe_x0"] == 0.0 and grip["fe_x1"] == -0.04 and grip["dx"] == 0.04
    assert (
        grip["cell"] == "B:3:0"
        and grip["command"] == "retrieve_item"
        and grip["cid"] == "cid-1"
    )
    assert grip["tgt"] == {"x": 10.68, "y": 400.0, "s": 1, "zo": 11.385}
    assert grip["zt"] == 172.885 and grip["st"] == 46.0 and grip["ld"] is True
    assert grip["ax"] == {"x": 500.0, "y": 400.0, "z": 172.0, "s": 46.0}
    assert grip["op_pos"] == 0x0A and grip["gf"] == 0x30

    (retract,) = motion_log.grip("pick retract")
    assert retract["ok"] is True and "code" not in retract
    assert (retract["obj"], retract["pos"], retract["drop"]) == ("INNER", 0x13, 1)
    assert retract["reseated"] is True
    assert "cmd" not in retract
    # The slip is timed against z: still 0x24 near the shelf, 0x13 with drop once z withdrew.
    samples = retract["rs"]
    assert 2 <= len(samples) <= 4
    assert samples[0][2] == 0x24 and samples[-1][2:5] == [0x13, 0x32, 1]
    assert [s[5] for s in samples] == sorted((s[5] for s in samples), reverse=True)
    assert retract["ret0"] <= retract["rs_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retract_state",
    [(INNER_DROPPED, 0x3B, 0x32), (NONE_DROPPED, 0x13, 0x00), (NONE, 0xFD, 0x00)],
    ids=["drop_past_the_margin", "drop_without_contact", "no_contact"],
)
async def test_a_retract_without_a_grip_in_the_window_still_fails_and_is_recorded_first(
    motion_log, caplog, retract_state
):
    # open_position 0x0A: the window ends at 0x3A.
    bus = ToolBus({"safe_open": SAFE_OPEN, "open": [*CONTACT, retract_state]})
    tool = build_tool(bus)
    seen_at_fault: list[dict] = []
    tool._handle_fault = AsyncMock(
        side_effect=lambda _exc: seen_at_fault.extend(motion_log.grip("pick retract"))
    )

    with caplog.at_level(logging.WARNING, logger="openshelf_os.tool"):
        with pytest.raises(GripVerificationError, match="No grip on retract") as raised:
            await tool.pick(COORD)

    assert raised.value.failure_code == GRIP_DROPPED_CODE
    ((ok, code, pos, reseated),) = [
        (r["ok"], r["code"], r["pos"], r.get("reseated")) for r in seen_at_fault
    ]
    assert (ok, code, pos, reseated) == (
        False,
        GRIP_DROPPED_CODE,
        retract_state[1],
        None,
    )
    assert not [r for r in caplog.records if "re-seated" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_pick_grip_adds_six_bounded_drive_reads_and_low_rate_retract_samples(
    motion_log,
):
    bus = ToolBus({"safe_open": SAFE_OPEN, "open": [*CONTACT, (INNER, 0x24, 0x32)]})
    tool = build_tool(bus)

    await tool.pick(COORD)

    # x and z: one following-error read each before the fingers move, then following error and
    # position each after they stop.
    assert bus.drive_reads() == [
        (X, 0x1012),
        (Z, 0x1012),
        (X, 0x1012),
        (X, 0x602C),
        (Z, 0x1012),
        (Z, 0x602C),
    ]
    assert all(
        kwargs == {"attempts": 1, "modbus_retries": 0, "modbus_timeout_s": 0.1}
        for unit, _, kwargs in bus.reads
        if unit in (X, Z)
    )
    sampled = [kwargs for unit, _, kwargs in bus.reads if unit == GRIPPER and kwargs]
    # 0.36 s of retract at one sample per 0.1 s, each one bounded attempt.
    assert 2 <= len(sampled) <= 4
    assert all(
        kwargs["attempts"] == 1 and kwargs["modbus_timeout_s"] == 0.05
        for kwargs in sampled
    )
    assert [r["ok"] for r in motion_log.records if r["kind"] == "grip"] == [True, True]


@pytest.mark.asyncio
async def test_telemetry_off_a_pick_and_place_read_what_the_checks_need_and_record_nothing(
    motion_log, monkeypatch, caplog
):
    monkeypatch.setattr(hardware.motors.motion_log, "ENABLED", False)
    # The tray re-seats before the retract check: that check, the place arrival check and their
    # warnings do not depend on telemetry.
    bus = ToolBus(
        {
            "safe_open": SAFE_OPEN,
            "open": [*CONTACT, (INNER_DROPPED, 0x13, 0x32)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)

    with caplog.at_level(logging.WARNING, logger="openshelf_os"):
        await tool.pick(COORD)
        await tool.place(COORD)

    tool._handle_fault.assert_not_awaited()
    assert [r.getMessage().split(":")[0] for r in caplog.records] == [
        "grip re-seated on retract",
        "grip re-seated on place arrival",
    ]
    # main's gripper reads, each unbounded: safe open 2, grip 3, retract check 1, place arrival
    # 1, release 2. No x or z drive read, no retract sample, trace or record.
    assert [(unit, kwargs) for unit, _, kwargs in bus.reads] == [(GRIPPER, {})] * 9
    assert tool._gs.last_trace is None
    assert motion_log.records == []


@pytest.mark.asyncio
async def test_telemetry_failures_leave_the_pick_untouched(monkeypatch):
    bus = ToolBus({"safe_open": SAFE_OPEN, "open": [*CONTACT, (INNER, 0x24, 0x32)]})
    tool = build_tool(bus)
    bus.dead_units.update((X, Z))
    tool._gs.read_state_bounded = AsyncMock(side_effect=ModbusError("no response"))

    def broken_write(*_args, **_kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(
        hardware.motors.motion_log, "MOTION_LOG", SimpleNamespace(write=broken_write)
    )

    await tool.pick(COORD)

    # The before reads failed, so no after reads were spent on those axes.
    assert bus.drive_reads() == [(X, 0x1012), (Z, 0x1012)]
    tool._handle_fault.assert_not_awaited()


@pytest.mark.asyncio
async def test_place_records_arrival_release_and_the_retracted_tray_clear_outcome(
    motion_log,
):
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)
    tool._tray_clear_check = AsyncMock(
        return_value=SimpleNamespace(
            verdict="blocked",
            enforce=False,
            details={
                "coverage": 0.417,
                "longest_gap": 3,
                "reason": None,
                "frame_age_ms": 120,
                "looks": ["blocked", "blocked"],
            },
        )
    )

    await tool.place(COORD, loaded=False)

    arrival, release, retracted = (
        motion_log.grip(label)[0]
        for label in ("place arrival", "place release", "place retracted")
    )
    assert arrival["ok"] is True and arrival["pos"] == 0x12 and "cmd" not in arrival
    assert (
        release["ok"] is True and release["cmd"] == "close" and release["p_end"] == 0xFD
    )
    assert release["zt"] == 171.885 and release["ld"] is False and "fe_z0" in release
    assert retracted["ok"] is True and "obj" not in retracted and "cmd" not in retracted
    assert retracted["tc"] == {
        "v": "blocked",
        "enf": False,
        "cov": 0.417,
        "gap": 3,
        "age_ms": 120,
        "looks": ["blocked", "blocked"],
    }
    assert retracted["ret0"] <= retracted["ret1"]
    # The release adds the same six bounded x and z reads as a pick grip.
    assert bus.drive_reads() == [
        (X, 0x1012),
        (Z, 0x1012),
        (X, 0x1012),
        (X, 0x602C),
        (Z, 0x1012),
        (Z, 0x602C),
    ]


@pytest.mark.asyncio
async def test_a_place_that_still_touches_the_tray_is_recorded_before_the_fault_handler_runs(
    motion_log,
):
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (0xB1, 0x90, 0x40)],
        }
    )
    tool = build_tool(bus)
    seen_at_fault: list[dict] = []
    tool._handle_fault = AsyncMock(
        side_effect=lambda _exc: seen_at_fault.extend(motion_log.grip("place release"))
    )

    with pytest.raises(GripVerificationError) as raised:
        await tool.place(COORD)

    assert raised.value.failure_code == GRIP_RELEASE_FAILED_CODE
    tool.retract_empty.assert_not_awaited()
    assert [(r["ok"], r["code"], r["obj"]) for r in seen_at_fault] == [
        (False, GRIP_RELEASE_FAILED_CODE, "OUTER")
    ]


@pytest.mark.asyncio
async def test_an_enforced_tray_clear_stop_is_recorded_before_it_raises(motion_log):
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)
    tool._tray_clear_check = AsyncMock(
        return_value=SimpleNamespace(verdict="blocked", enforce=True, details={})
    )
    seen_at_fault: list[dict] = []
    tool._handle_fault = AsyncMock(
        side_effect=lambda _exc: seen_at_fault.extend(
            motion_log.grip("place retracted")
        )
    )

    with pytest.raises(GripVerificationError) as raised:
        await tool.place(COORD)

    assert raised.value.failure_code == TRAY_LEFT_ON_TOOL_CODE
    assert [(r["ok"], r["code"], r["tc"]["v"]) for r in seen_at_fault] == [
        (False, TRAY_LEFT_ON_TOOL_CODE, "blocked")
    ]


@pytest.mark.asyncio
async def test_io_box_check_records_its_failure_with_the_robot_context(motion_log):
    robot = Robot.__new__(Robot)
    robot._operation_context = dict(CONTEXT)
    listener_calls = []
    robot._operation_context_listener = listener_calls.append
    robot._tool = SimpleNamespace(
        is_grip_detection_enabled=True,
        _gs=SimpleNamespace(
            read_state=AsyncMock(
                return_value=GripState(INNER_DROPPED, 0, 0x3B, 0x32, open_position=0x0A)
            )
        ),
        _operation_context_provider=robot.operation_context_snapshot,
    )

    with pytest.raises(GripperError, match="No grip on io place retract") as raised:
        await robot._require_tray_held("io place retract", GRIP_IO_BOX_FAILED_CODE)

    assert raised.value.failure_code == GRIP_IO_BOX_FAILED_CODE
    (record,) = motion_log.grip("io place retract")
    assert (
        record["ok"] is False
        and record["code"] == GRIP_IO_BOX_FAILED_CODE
        and record["drop"] == 1
    )
    assert record["cell"] == "B:3:0" and record["phase"] == "io_place.pick_from_shelf"
    # Reading the context notifies nobody and hands out a copy.
    assert listener_calls == []
    robot.operation_context_snapshot()["phase"] = "changed"
    assert robot._operation_context["phase"] == "io_place.pick_from_shelf"


def sampling_tool(read) -> SimpleNamespace:
    return SimpleNamespace(
        _gs=SimpleNamespace(read_state_bounded=read),
        _mg=SimpleNamespace(_cur_pos=150.0),
        _ms=None,
    )


@pytest.mark.asyncio
async def test_retract_sampler_caps_its_samples(monkeypatch, motion_log):
    monkeypatch.setattr(grip_telemetry, "RETRACT_SAMPLE_PERIOD_S", 0.002)
    read = AsyncMock(return_value=GripState(INNER, 0, 0x13, 0x32))
    event = GripEvent(sampling_tool(read), "pick retract")

    async with event.sampling_gripper(dense=False):
        await asyncio.sleep(0.4)

    assert len(event.samples) == grip_telemetry.RETRACT_SAMPLE_MAX == read.await_count
    assert event.samples[0][2:] == [0x13, 0x32, 0, 150.0, None]


@pytest.mark.asyncio
async def test_retract_sampler_stops_promptly_and_skips_ticks_a_slow_read_covered(
    motion_log,
):
    async def slow_read(_timeout):
        await asyncio.sleep(0.25)
        return GripState(INNER, 0, 0x13, 0x32)

    read = AsyncMock(side_effect=slow_read)
    event = GripEvent(sampling_tool(read), "pick retract")

    async with event.sampling_gripper(dense=False):
        await asyncio.sleep(0.62)
        body_done = time.monotonic()
    stopped_in = time.monotonic() - body_done

    # Reads at 0.1, ~0.4 and ~0.7 s, never back to back; the stop waits out at most the read in flight.
    assert read.await_count <= 3 and event.samples_skipped >= 2
    assert stopped_in < grip_telemetry.RETRACT_SAMPLER_STOP_TIMEOUT_S + 0.05


@pytest.mark.asyncio
async def test_retract_sampler_never_raises_and_a_failing_retract_keeps_its_exception(
    motion_log,
):
    read = AsyncMock(side_effect=ModbusError("no response"))
    event = GripEvent(sampling_tool(read), "pick retract", op="pick")
    retract_error = RuntimeError("z stalled")

    with pytest.raises(RuntimeError) as raised:
        async with event.sampling_gripper(dense=False):
            await asyncio.sleep(0.25)
            raise retract_error

    assert raised.value is retract_error
    (record,) = motion_log.grip("pick retract")
    assert (
        record["ok"] is False
        and record["err"] == "RuntimeError"
        and record["rs_fail"] == 2
    )


@pytest.mark.asyncio
async def test_retract_sampler_leaves_a_silent_gripper_alone_after_three_failures(
    motion_log,
):
    read = AsyncMock(side_effect=ModbusError("no response"))
    event = GripEvent(sampling_tool(read), "pick retract")

    async with event.sampling_gripper():
        await asyncio.sleep(0.65)

    # The dense and 100 ms samplers share one failure budget.
    assert read.await_count == grip_telemetry.RETRACT_SAMPLE_MAX_FAILURES == 3
    assert event.dense.failures == 3 and event.coarse.failures == 0


@pytest.mark.asyncio
async def test_a_cancelled_retract_cancels_the_sampler(motion_log):
    read = AsyncMock(return_value=GripState(INNER, 0, 0x13, 0x32))
    event = GripEvent(sampling_tool(read), "pick retract")
    before = asyncio.all_tasks()

    async def retract():
        async with event.sampling_gripper():
            await asyncio.sleep(10)

    task = asyncio.create_task(retract())
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert asyncio.all_tasks() - before == set()
    assert motion_log.grip("pick retract") == []


def grip_script(position: int) -> dict[str, list[tuple[int, int, int]]]:
    return {
        "safe_open": list(SAFE_OPEN),
        "open": [(MOVING, 0x90, 0x30), (INNER, position, 0x32)],
    }


@pytest.mark.asyncio
async def test_a_pick_grip_off_its_cell_baseline_is_logged_and_still_passes(
    motion_log, caplog
):
    # lb4a-9 B:6:0 v1: 22 against the cell's 20, then a slip on retract (2026-12-13).
    bus = ToolBus(grip_script(0x14))
    tool = build_tool(bus)
    tool.retract = AsyncMock()

    with caplog.at_level(logging.WARNING, logger="openshelf_os.grip_telemetry"):
        for position in (0x14, 0x14, 0x13, 0x15, 0x16):
            bus.scripts = grip_script(position)
            await tool.pick(COORD)

    grips = motion_log.grip("pick grip")
    assert [(g["pos"], g["nb"], g.get("base"), g.get("dev")) for g in grips] == [
        (0x14, 0, None, None),
        (0x14, 1, 20, 0),
        (0x13, 2, 20, -1),
        (0x15, 3, 20, 1),
        (0x16, 4, 20, 2),
    ]
    assert all(g["ok"] is True for g in grips)
    (warning,) = [r for r in caplog.records if "off cell baseline" in r.getMessage()]
    assert warning.levelno == logging.WARNING and warning.cell == "B:3:0"
    assert "pos=0x16 base=20.0 dev=+2.0 nb=4" in warning.getMessage()
    tool._handle_fault.assert_not_awaited()
    assert "nb" not in motion_log.grip("pick retract")[0]


@pytest.mark.asyncio
async def test_a_failed_grip_is_compared_but_never_joins_the_baseline(motion_log):
    bus = ToolBus(grip_script(0x13))
    tool = build_tool(bus)
    tool.retract = AsyncMock()
    for _ in range(3):
        bus.scripts = grip_script(0x13)
        await tool.pick(COORD)

    # open_position 0x0A: contact past 0x3A is out of the grip window and fails the pick.
    bus.scripts = grip_script(0x40)
    with pytest.raises(GripVerificationError):
        await tool.pick(COORD)
    bus.scripts = grip_script(0x13)
    await tool.pick(COORD)

    grips = motion_log.grip("pick grip")
    assert [(g["ok"], g["nb"], g["dev"]) for g in grips[3:]] == [
        (False, 3, 45),
        (True, 3, 0),
    ]


def test_grip_baselines_key_by_target_restart_per_activation_and_stay_bounded(
    monkeypatch,
):
    monkeypatch.setattr(grip_telemetry, "GRIP_BASELINE_MAX_CELLS", 2)
    baselines = grip_telemetry.GripBaselines()
    key = grip_telemetry._baseline_key(
        {"tgt": {"x": 10.684, "y": 400.0, "s": 1, "zo": 1.0}}
    )
    assert key == "10.7/400.0/1"
    assert grip_telemetry._baseline_key({"tgt": {"x": None, "y": 1.0}}) is None

    for position in range(12):
        baselines.observe(key, position, 1, keep=True)
    # The last ten: 2..11.
    assert baselines.observe(key, 7, 1, keep=False) == {
        "nb": 10,
        "base": 6.5,
        "dev": 0.5,
    }
    assert baselines.observe(key, 7, 2, keep=True) == {"nb": 0}
    baselines.observe("B:0:0", 1, 2, keep=True)
    baselines.observe("B:0:1", 1, 2, keep=True)
    assert baselines.observe(key, 7, 2, keep=False) == {"nb": 0}


async def withdraw_z(
    tool, *, start: float, mm_per_10ms: float, to: float, setup_s=0.0, **_kwargs
) -> None:
    """z leaving the cell as the motor's wait loop caches it: `setup_s` of move setup writes up
    to its trigger, then one position per 10 ms over the first 25 mm, then the rest in 0.3 s."""
    await asyncio.sleep(setup_s)
    tool._mg._move_triggered_at = time.monotonic()
    z = start
    while z > start - 25.0:
        z -= mm_per_10ms
        tool._mg._cur_pos = z
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.15)
    tool._mg._cur_pos = (z + to) / 2
    await asyncio.sleep(0.15)
    tool._mg._cur_pos = to


def gaps(samples: list[list]) -> list[int]:
    return [b[0] - a[0] for a, b in itertools.pairwise(samples)]


@pytest.mark.asyncio
async def test_a_pick_retract_samples_every_20ms_over_the_first_20mm_then_every_100ms(
    motion_log,
):
    bus = ToolBus({"safe_open": SAFE_OPEN, "open": [*CONTACT, (INNER, 0x24, 0x32)]})
    tool = build_tool(bus)
    tool.retract = AsyncMock(
        side_effect=functools.partial(
            withdraw_z, tool, start=172.0, mm_per_10ms=0.5, to=1.0
        )
    )

    await tool.pick(COORD)

    (retract,) = motion_log.grip("pick retract")
    dense, coarse = retract["rd"], retract["rs"]
    # 20 mm at 50 mm/s: ~0.4 s of 20 ms samples, each z still inside the window but the last.
    assert 12 <= len(dense) <= 26
    assert all(172.0 - s[5] < 20.0 for s in dense[:-1]) and dense[0][5] >= 169.0
    assert sorted(gaps(dense))[len(dense) // 2] <= 30
    assert dense[0][1:5] == [1, 0x24, 0x32, 0] and dense[0][6] == 46.0
    # Then the 100 ms samples, from where the dense window ended.
    assert coarse[0][0] > dense[-1][0] and all(s[5] <= 152.0 for s in coarse)
    assert all(g >= 80 for g in gaps(coarse))
    sampled = [kwargs for unit, _, kwargs in bus.reads if unit == GRIPPER and kwargs]
    assert len(sampled) == len(dense) + len(coarse)
    assert all(
        kwargs["attempts"] == 1 and kwargs["modbus_retries"] == 0 for kwargs in sampled
    )
    assert [k["modbus_timeout_s"] for k in sampled[: len(dense)]] == [0.03] * len(dense)
    assert "rd_fail" not in retract and "rd_skip" not in retract


@pytest.mark.asyncio
async def test_a_place_retract_samples_only_the_first_20mm(motion_log):
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)
    tool.retract_empty = AsyncMock(
        side_effect=functools.partial(
            withdraw_z, tool, start=171.0, mm_per_10ms=0.5, to=1.0
        )
    )

    await tool.place(COORD, loaded=False)

    (retracted,) = motion_log.grip("place retracted")
    assert 12 <= len(retracted["rd"]) <= 26 and "rs" not in retracted
    assert retracted["rd"][0][2] == 0xFD and retracted["rd"][0][5] >= 168.0
    assert retracted["ret0"] <= retracted["rs_at"] <= retracted["ret1"]


@pytest.mark.asyncio
async def test_the_dense_samples_wait_for_zs_trigger_and_never_meet_its_setup_writes(
    motion_log,
):
    """lb4a-9: z's ~12 setup writes take ~150-200 ms after ret0; gripper frames there would push
    z's trigger back and change the relative z/stage start of the control arm."""
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)
    reads_at_trigger = []

    async def retract_empty(**kwargs):
        await asyncio.sleep(0.15)
        reads_at_trigger.append(len(bus.reads))
        await withdraw_z(tool, start=171.0, mm_per_10ms=0.5, to=1.0)

    tool.retract_empty = AsyncMock(side_effect=retract_empty)

    await tool.place(COORD, loaded=False)

    (retracted,) = motion_log.grip("place retracted")
    assert not [r for r in bus.reads[: reads_at_trigger[0]] if r[0] == GRIPPER and r[2]]
    assert 12 <= len(retracted["rd"]) <= 26 and retracted["rd"][0][0] >= 150


@pytest.mark.asyncio
async def test_a_failing_place_retract_is_recorded_with_its_samples_before_it_raises(
    motion_log,
):
    bus = ToolBus(
        {
            "idle": [(INNER, 0x12, 0x30)],
            "close": [(MOVING, 0x60, 0x20), (NONE, 0xFD, 0x00)],
        }
    )
    tool = build_tool(bus)

    async def stalls(**_kwargs):
        tool._mg._move_triggered_at = time.monotonic()
        await asyncio.sleep(0.07)
        raise RuntimeError("z stalled")

    tool.retract_empty = AsyncMock(side_effect=stalls)

    with pytest.raises(Exception, match="z stalled"):
        await tool.place(COORD, loaded=False)

    (retracted,) = motion_log.grip("place retracted")
    assert retracted["ok"] is False and retracted["err"] == "RuntimeError"
    assert 2 <= len(retracted["rd"]) <= 4


@pytest.mark.asyncio
async def test_a_z_that_never_moves_ends_the_dense_window_on_its_time_bound(
    monkeypatch, motion_log
):
    monkeypatch.setattr(grip_telemetry, "RETRACT_DENSE_MAX_S", 0.15)
    read = AsyncMock(return_value=GripState(INNER, 0, 0x13, 0x32))
    event = GripEvent(sampling_tool(read), "pick retract")

    async with event.sampling_gripper():
        await asyncio.sleep(0.45)

    assert 4 <= len(event.dense.samples) <= 8
    assert 1 <= len(event.coarse.samples) <= 3
    assert event.coarse.samples[0][0] >= 150


@pytest.mark.asyncio
async def test_the_dense_window_is_capped_and_skips_ticks_a_slow_read_covered(
    monkeypatch, motion_log
):
    monkeypatch.setattr(grip_telemetry, "RETRACT_DENSE_MAX", 5)

    async def slow_read(_timeout):
        await asyncio.sleep(0.05)
        return GripState(INNER, 0, 0x13, 0x32)

    read = AsyncMock(side_effect=slow_read)
    event = GripEvent(sampling_tool(read), "place retracted")

    async with event.sampling_gripper(coarse=False):
        await asyncio.sleep(0.6)
        body_done = time.monotonic()
    stopped_in = time.monotonic() - body_done

    assert read.await_count == len(event.dense.samples) == 5
    assert event.dense.skipped >= 5 and min(gaps(event.dense.samples)) >= 40
    assert stopped_in < 0.05

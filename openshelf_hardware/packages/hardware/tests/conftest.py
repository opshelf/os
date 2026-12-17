from pathlib import Path
from unittest.mock import AsyncMock, Mock

import hardware.motors.motion_log
import hardware.motors.motion_start
import hardware.motors.motor
import pytest


@pytest.fixture(autouse=True)
def motion_fault_dumps_stay_out_of_the_runtime_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dump directory is relative to the working directory, so a run started from
    # openshelf_hardware/ wrote test dumps next to a device's real ones, where the
    # newest-256 prune could evict them.
    monkeypatch.setattr(
        hardware.motors.motor, "MOTION_FAULT_DUMP_DIR", tmp_path / "motion_faults"
    )


@pytest.fixture(autouse=True)
def motion_log_stays_out_of_the_runtime_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log = hardware.motors.motion_log.MotionLog(tmp_path / "motion_log")
    monkeypatch.setattr(hardware.motors.motion_log, "MOTION_LOG", log)
    # The drive tests cover telemetry on; a test of it off turns it off before building a motor.
    monkeypatch.setattr(hardware.motors.motion_log, "ENABLED", True)
    yield log
    log.close()


@pytest.fixture(autouse=True)
def motion_starts_do_not_carry_over_between_tests():
    # A ramp recorded by one test's start would hold the next test's starts.
    hardware.motors.motion_start.reset()
    yield
    hardware.motors.motion_start.reset()


@pytest.fixture
def mock_controller() -> AsyncMock:
    controller = AsyncMock()
    controller.write_single_register = AsyncMock()
    controller.read_holding_registers = AsyncMock(return_value=(1 << 5) | (1 << 6))
    controller.read_holding_register_block = AsyncMock(
        return_value=((1 << 5) | (1 << 6), 0)
    )
    controller.client = Mock()
    controller.client.connected = True
    return controller

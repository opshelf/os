"""A config.json the cherry picker cannot run on safely is refused when it is loaded or saved,
not when the robot next boots or moves."""

import pytest
from openshelf_os.cherry_picker.models import CherryPickerConfig
from pydantic import ValidationError


def axis(name: str, unit: int, enabled: bool = True) -> dict:
    return {
        "motor_name": name,
        "motor_id": unit,
        "enabled": enabled,
        "Ip": 10,
        "dr": 1,
        "mpr": 40,
        "rpm": 100,
        "ret_rpm": 50,
        "accel": 1000,
        "lim": 200,
    }


GANTRY = [axis("cp_x", 1), axis("cp_y", 3), axis("cp_z", 4)]
BUS = {"port": "/dev/ttyUSB0", "baudrate": 115200}


@pytest.mark.parametrize(
    "config, reason",
    [
        # Two drives answering one id: a command meant for one moves the other.
        ({"motors": GANTRY, "revolute": {"motor_id": 4}}, "share bus ids"),
        # Enabled without Z: the gantry cannot keep the gripper out of the racks.
        (
            {"enabled": True, "bus": BUS, "motors": GANTRY[:2] + [axis("cp_z", 4, enabled=False)]},
            "cp_z",
        ),
        # Enabled without a bus: nothing to reach the drives on.
        ({"enabled": True, "motors": GANTRY}, "needs its bus"),
    ],
)
def test_a_cherry_picker_config_it_cannot_run_on_is_refused(config, reason):
    with pytest.raises(ValidationError, match=reason):
        CherryPickerConfig.model_validate(config)


def test_a_complete_gantry_is_accepted():
    # Refusing it would leave a cherry picker robot unable to boot.
    assert CherryPickerConfig.model_validate({"enabled": True, "bus": BUS, "motors": GANTRY}).enabled

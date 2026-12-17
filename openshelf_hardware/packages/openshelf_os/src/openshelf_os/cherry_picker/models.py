"""Config models for the cherry picker's motors, and the names and ids that identify them."""

from enum import IntEnum, StrEnum

from openshelf_os.config.motor_models import Motor as MotorConfig


class CherryPickerMotorName(StrEnum):
    """The motor_name of each cherry picker axis.

    Kept apart from MotorName: Motor gives "y_axis" the LB4A lift's 6 A current, brake and
    parking, and this Y is a horizontal gantry axis.
    """

    X = "cp_x"
    Y = "cp_y"
    Z = "cp_z"


class CherryPickerMotorId(IntEnum):
    """Modbus unit id of each axis drive on the cherry picker's motor bus."""

    X = 1
    Y = 3
    Z = 4


class CherryPickerMotorConfig(MotorConfig):
    """A cherry picker axis: the shared motor settings under the cherry picker's names and ids."""

    motor_name: CherryPickerMotorName  # type: ignore[assignment]
    motor_id: CherryPickerMotorId  # type: ignore[assignment]

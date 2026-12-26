"""The cherry picker's revolute: turns the tube gripper, on an IC42 integrated stepper.

Ported from cherrypicker_app.py ("Spin"). It has no homing: positions are encoder counts from
wherever the drive powered up. Behaviour is from the script, unverified here.
"""

from hardware.controller import SharedModbusController
from hardware.exceptions import MotorError, MotorTimeoutError
from hardware.motors.ic42_drive import IC42Drive

from openshelf_os.cherry_picker.models import CherryPickerMotorName, RevoluteConfig

NAME = CherryPickerMotorName.REVOLUTE
COUNTS_PER_REV = 12_000  # measured at the output by marking one full turn; the driver says 4000
POSITION_TOLERANCE_COUNTS = 30  # about 0.9 degrees
START_TIMEOUT_S = 1.0  # the encoder must have left the start by then
MOVE_TIMEOUT_S = 8.0
ARRIVED_STABLE_READS = 3
STOPPED_SHORT_STABLE_READS = 10


def degrees_to_counts(degrees: float) -> int:
    """Encoder counts for an output angle in degrees, rounded to the nearest count."""
    return round(degrees * COUNTS_PER_REV / 360.0)


def counts_to_degrees(counts: int) -> float:
    """Output angle in degrees for encoder counts."""
    return counts * 360.0 / COUNTS_PER_REV


class Revolute:
    """Turns the tube gripper to an angle and confirms it arrived.

    Angles and counts are relative to the power-up position: there is no homing, so the
    same angle can point a different way after the drive loses power. Not safe for
    concurrent commands: the caller serializes motion.
    """

    # the angle for every pick and place, in degrees from the power-up position
    PICK_PLACE_DEGREES = 45.0

    def __init__(self, controller: SharedModbusController, config: RevoluteConfig) -> None:
        """Create the drive for `config.motor_id`. Nothing is sent until the first move."""
        self.config = config
        self.drive = IC42Drive(controller, config.motor_id, NAME)

    async def move_to(self, target_counts: int) -> int:
        """Absolute move to `target_counts`; returns the position it arrived at.

        Succeeds only within POSITION_TOLERANCE_COUNTS of the target: a driver that accepts
        the command and never runs otherwise reads as settled at its old position. Raises
        MotorError if it never starts or stops short and MotorTimeoutError after
        MOVE_TIMEOUT_S. It sends no stop on failure (the script never did; see drive.stop()).
        """
        target = int(target_counts)
        start = await self.drive.read_position()
        if abs(start - target) <= POSITION_TOLERANCE_COUNTS:
            return start
        await self.drive.move_absolute(target, self.config.speed_rpm)

        last = start
        stable = 0
        async for elapsed, position in self.drive.poll_positions(MOVE_TIMEOUT_S):
            stable = stable + 1 if position == last else 0
            last = position
            if abs(position - target) <= POSITION_TOLERANCE_COUNTS:
                if stable >= ARRIVED_STABLE_READS:
                    return position
                continue
            if abs(position - start) <= POSITION_TOLERANCE_COUNTS:
                if elapsed > START_TIMEOUT_S:
                    raise MotorError(
                        f"{NAME} never started toward {target} "
                        f"(still at {position}; {await self.drive.diag()})"
                    )
            elif stable >= STOPPED_SHORT_STABLE_READS:
                raise MotorError(
                    f"{NAME} stopped short of {target} at {position} ({await self.drive.diag()})"
                )
        raise MotorTimeoutError(
            f"{NAME} move to {target} timed out at {last} ({await self.drive.diag()})"
        )

    async def rotate_to(self, degrees: float) -> float:
        """move_to in degrees from the power-up position; returns the arrived angle."""
        return counts_to_degrees(await self.move_to(degrees_to_counts(degrees)))

    async def read_degrees(self, *, bounded: bool = False) -> float:
        """Current angle in degrees from the power-up position. `bounded` makes the read one
        short try (see IC42Drive.read_position)."""
        return counts_to_degrees(await self.drive.read_position(bounded=bounded))

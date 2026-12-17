"""The cherry picker: picks tubes out of racks and places them in other racks.

It owns the gantry (X, Y, Z), the tube gripper and the revolute, and the rules that involve
more than one of them.
"""

import contextlib
from collections.abc import Iterator, Sequence

from hardware.controller import SharedModbusController
from hardware.curtain import MotionSafetyInterlock

from openshelf_os.cherry_picker.gantry import CherryPickerGantry
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorConfig,
    RevoluteConfig,
    TubeGripperConfig,
)
from openshelf_os.cherry_picker.revolute import Revolute
from openshelf_os.cherry_picker.tube_gripper import TubeGripper
from openshelf_os.exceptions import MovementError


class CherryPicker:
    def __init__(
        self,
        motorcontroller: SharedModbusController,
        motors: Sequence[CherryPickerMotorConfig],
        safety: MotionSafetyInterlock | None = None,
        tube_gripper: TubeGripperConfig | None = None,
        revolute: RevoluteConfig | None = None,
    ) -> None:
        self.gantry = CherryPickerGantry(motorcontroller, motors, safety)
        self.tube_gripper = TubeGripper(motorcontroller, tube_gripper or TubeGripperConfig())
        self.revolute = Revolute(motorcontroller, revolute or RevoluteConfig())
        self._is_in_motion = False

    async def initialize(self) -> None:
        """Configure and home the gantry, then home the tube gripper. Run once after
        connecting, before any move."""
        with self._exclusive_motion():
            await self.gantry.initialize()
            await self.tube_gripper.home()

    async def home(self) -> None:
        """Home the gantry, then the tube gripper.

        The gantry goes first so Z is up before the jaws crash open and closed: lowered into a
        rack they could hit the neighbouring tubes. If the gantry fails, the gripper does not
        move. Homing the gripper drops anything it holds. The revolute has no home.
        """
        with self._exclusive_motion():
            await self.gantry.home()
            await self.tube_gripper.home()

    @contextlib.contextmanager
    def _exclusive_motion(self) -> Iterator[None]:
        if self._is_in_motion:
            raise MovementError("The cherry picker is already moving")
        self._is_in_motion = True
        try:
            yield
        finally:
            self._is_in_motion = False

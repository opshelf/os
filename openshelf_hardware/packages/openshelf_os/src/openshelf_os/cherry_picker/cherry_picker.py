"""The cherry picker: picks tubes out of racks and places them in other racks.

It owns the gantry (X, Y, Z), the tube gripper and the revolute, and the rules that involve
more than one of them.
"""

import contextlib
from collections.abc import Iterator

from hardware.controller import SharedModbusController
from hardware.curtain import MotionSafetyInterlock

from openshelf_os.cherry_picker.gantry import CherryPickerGantry
from openshelf_os.cherry_picker.models import CherryPickerConfig
from openshelf_os.cherry_picker.revolute import Revolute
from openshelf_os.cherry_picker.tube_gripper import TubeGripper
from openshelf_os.exceptions import ConfigError, MovementError


class CherryPicker:
    """The whole cherry picker: `gantry`, `tube_gripper` and `revolute`, and the rules between
    them. One of its own motions runs at a time."""

    def __init__(
        self,
        motorcontroller: SharedModbusController,
        config: CherryPickerConfig,
        safety: MotionSafetyInterlock | None = None,
    ) -> None:
        """Build every motor from `config` (robot.cherry_picker in config.json). Nothing is sent
        to the drives: call initialize() before the first move. Raises ConfigError if the
        config has the cherry picker disabled. `safety` is passed on to the gantry motors."""
        if not config.enabled:
            raise ConfigError("The cherry picker is disabled in config")
        self.config = config
        self.gantry = CherryPickerGantry(motorcontroller, config.motors, safety)
        self.tube_gripper = TubeGripper(motorcontroller, config.tube_gripper)
        self.revolute = Revolute(motorcontroller, config.revolute)
        self._is_in_motion = False

    async def initialize(self) -> None:
        """Configure and home the gantry, then home the tube gripper. Run once after
        connecting, before any move."""
        with self._exclusive_motion():
            await self.gantry.initialize()
            await self.tube_gripper.home()

    async def configure(self) -> None:
        """Write the gantry drives' settings without moving anything. The tube gripper and
        revolute have nothing to configure; home() must follow before any move."""
        with self._exclusive_motion():
            await self.gantry.configure()

    async def stop(self) -> None:
        """Stop the gantry. Not refused while moving: it is how a motion is cut short.

        The tube gripper and revolute are not sent a stop: on the tube gripper one was seen to
        leave the drive stuck "running", and stopping either is unverified on hardware.
        """
        await self.gantry.stop()

    def cleanup(self) -> None:
        """Release the gantry motors' background tasks, at shutdown."""
        self.gantry.cleanup()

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
        """Refuse a cherry picker motion while another runs, rather than queue it."""
        if self._is_in_motion:
            raise MovementError("The cherry picker is already moving")
        self._is_in_motion = True
        try:
            yield
        finally:
            self._is_in_motion = False

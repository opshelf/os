"""The cherry picker's laser distance sensor (an NA-W9308 beside the tube gripper), on the cherry
picker's own bus. Reads through the shared LaserSensor and says whether a reading is a real
return."""

import logging

from hardware.controller import SharedModbusController
from hardware.laser import LaserSensor

from openshelf_os.cherry_picker.models import LaserRange, LaserReading
from openshelf_os.config.laser_models import LaserConfig

LOG = logging.getLogger(__name__)

RANGE = LaserRange()


class CherryPickerLaser:
    """The laser distance sensor, read as a distance and whether it is in range.

    LaserSensor reads only the low word of the W9308's 32-bit distance. A real return
    (60-140 mm, 6000-14000 counts) always fits it; anything outside the range, 0 (no return)
    included, reads as nothing detected rather than as a distance.
    """

    def __init__(self, controller: SharedModbusController, config: LaserConfig) -> None:
        """Build the sensor from `config` (robot.cherry_picker.laser). Nothing is sent to it."""
        self.config = config
        self.sensor = LaserSensor(
            modbus_controller=controller,
            device_id=config.device_id,
            read_function_code=config.read_function_code,
            register_address=config.register_address,
            register_count=config.register_count,
            distance_register_index=config.distance_register_index,
            distance_scale_mm=config.distance_scale_mm,
        )

    async def read(self, *, timeout_s: float | None = None) -> LaserReading:
        """One distance and whether it is a real return. `timeout_s` makes it a single try
        with no retries, so a silent sensor cannot hold the bus. Raises the bus error if the
        sensor does not answer."""
        distance_mm = await self.sensor.read_distance_mm(timeout_s=timeout_s)
        in_range = RANGE.minimum_mm <= distance_mm <= RANGE.maximum_mm
        return LaserReading(distance_mm=distance_mm, in_range=in_range)

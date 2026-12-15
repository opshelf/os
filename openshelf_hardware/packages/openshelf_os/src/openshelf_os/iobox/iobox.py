import logging
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Optional

import openshelf_os.common as c
from hardware.controller import SharedModbusController as Controller
from openshelf_os.common import load_config_file
from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import ConfigError, IOBoxError
from openshelf_os.iobox.curtain import IOCurtain
from openshelf_os.iobox.door import IODoor, create_door_motor
from openshelf_os.iobox.scale_manager import DisabledScaleManager, ScaleManager

logger = logging.getLogger(__name__)


class IOBoxStatus(Enum):
    IDLE = 0
    READY = 1
    ERROR = 2


class IOBox:
    def __init__(self,
                 motorcontroller: Controller,
                 scalecontroller: Controller,
                 params: c.IOBlock,
                 safety=None,
                 gpio=None,
                 ):

        self._motorcontroller = motorcontroller
        self._status = IOBoxStatus.IDLE
        self._params = params
        self._gpio = gpio
        self._init_reporter: Callable[[str, str, str, str | None], None] | None = None

        self._curtain = IOCurtain(
            self._params,
            self._gpio,
            # The door is built below; the curtain only reports once configure() starts it.
            on_blocked=lambda: self._door.note_curtain_blocked(),
            emit_init=self._emit_init,
        )
        self._door = IODoor(
            create_door_motor(motorcontroller, self._params.motors, safety, self._gpio),
            self._params,
            curtain_blocked=self._curtain.get_state,
            on_fault=self._mark_error,
        )
        self._scale: ScaleManager | DisabledScaleManager = (
            ScaleManager(scalecontroller) if self._params.scale.enabled is True else DisabledScaleManager()
        )

    @property
    def door(self) -> IODoor:
        return self._door

    @property
    def curtain(self) -> IOCurtain:
        return self._curtain

    def _mark_error(self) -> None:
        self._status = IOBoxStatus.ERROR

    def reload_parameters(self) -> None:
        config = load_config_file(c.CONFIG_PATH)
        io_config = config.get("robot.io", None)

        if io_config is None:
            raise ConfigError("robot.io not found in config")

        self._params = io_config
        self._door.reload_parameters(io_config)
        self._curtain.reload_parameters(io_config)

        logger.info("IO parameters reloaded from config.json")

    def _emit_init(
        self,
        component: str,
        phase: str,
        detail: str = "",
        reason: str | None = None,
        code: str | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        reporter = getattr(self, "_init_reporter", None)
        if reporter is None:
            return
        try:
            reporter(component, phase, detail, reason, code, params)
        except Exception:
            pass

    async def _safe_post_configure(self, home_on_init: bool = True) -> None:
        steps: list[tuple[str, Callable[[], Awaitable[object]]]] = []
        if home_on_init is True:
            steps.append(("home_door", self._door.home))
        steps.extend(
            (
                ("refresh_door_state", self._door.refresh_state),
                ("configure_curtain", self._curtain.configure),
            )
        )
        for label, step in steps:
            try:
                await step()
            except Exception as e:
                logger.warning("init iobox %s failed: %s", label, e, exc_info=e)

    async def configure(self, isolate: bool = False, scale_bus_ready: bool = True, home_on_init: bool = True):
        door_motor = self._door.motor
        if door_motor is not None:
            try:
                await door_motor.configure()
                if home_on_init is False:
                    self._emit_init(MotorName.DOOR, "ready")
            except Exception as e:
                self._status = IOBoxStatus.ERROR
                if isolate is False:
                    raise IOBoxError(f"IOBox configuration failed: {e!s}") from e
                logger.warning("init door config failed: %s", e, exc_info=e)
        else:
            logger.info("Door motor disabled via config")

        if isinstance(self._scale, ScaleManager):
            self._scale.set_bus_ready(scale_bus_ready)
            if self._scale.ready is True:
                self._emit_init("scale", "ready")
            else:
                self._emit_init("scale", "failed", code="scale_bus_disconnected")
        else:
            logger.info("Scale disabled via config")

        if self._status is not IOBoxStatus.ERROR:
            self._status = IOBoxStatus.IDLE

        if isolate is True:
            await self._safe_post_configure(home_on_init=home_on_init)
        else:
            if home_on_init is True:
                await self._door.home()
            await self._door.refresh_state()
            await self._curtain.configure()

    @property
    def scale(self) -> ScaleManager | DisabledScaleManager:
        """The IO box scale, or a `DisabledScaleManager` when it is disabled in config."""
        return self._scale

    @property
    def scale_enabled(self) -> bool:
        """Whether the IO box has a scale (`robot.io.scale.enabled`)."""
        return self._scale.enabled

    async def get_weight(self) -> float | None:
        """Weigh the IO box load once it settles; None when disabled, empty or unreadable.

        Never raises: see `ScaleManager.weigh_load`.
        """
        return await self._scale.weigh_load()

    async def read_settled_weight(self, timeout_s: float) -> tuple[Optional[float], float]:
        """(grams, seconds waited) once the scale reports a stable reading, read the way the IO box
        guards read it. (None, waited) when the machine has no scale. Raises on a failed read or
        no stable reading within timeout_s: an unread box is not an empty one."""
        return await self._scale.read_settled(timeout_s)

    async def zero_scale_if_empty(self, timeout_s: float) -> str:
        """Zero the scale if it settles reading empty; see `ScaleManager.zero_if_empty`. Never raises."""
        return await self._scale.zero_if_empty(timeout_s)

    def mark_door_ready(self) -> None:
        if self._door.motor is not None and self._status is not IOBoxStatus.ERROR:
            self._emit_init("door", "ready")

    async def stop(self) -> None:
        errors = []

        try:
            await self._door.stop()
        except Exception as e:
            errors.append(f"Door motor stop failed: {e!s}")

        try:
            await self._curtain.stop()
        except Exception as e:
            errors.append(f"Curtain monitor stop failed: {e!s}")

        if errors:
            self._status = IOBoxStatus.ERROR
            raise IOBoxError("Stop errors: " + "; ".join(errors))

import logging
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Optional

import openshelf_os.common as c
from hardware.controller import SharedModbusController as Controller
from hardware.curtain import CurtainMonitor, CurtainSensor
from openshelf_os.common import load_config_file
from openshelf_os.config.motor_models import MotorName
from openshelf_os.exceptions import ConfigError, IOBoxError
from openshelf_os.iobox.door import IODoor, create_door_motor
from openshelf_os.iobox.scale_manager import DisabledScaleManager, ScaleManager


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
        self._logger = logging.getLogger(__name__).getChild("IOBox")
        self._gpio = gpio
        self._init_reporter: Callable[[str, str, str, str | None], None] | None = None

        self._door = IODoor(
            create_door_motor(motorcontroller, self._params.motors, safety, self._gpio),
            self._params,
            curtain_blocked=self.get_curtain_state,
            on_fault=self._mark_error,
        )
        self._scale: ScaleManager | DisabledScaleManager = (
            ScaleManager(scalecontroller) if self._params.scale.enabled is True else DisabledScaleManager()
        )
        self._curtain_monitors: list[CurtainMonitor] = []
        self._curtain_state: bool | None = None
        self._curtain_listener = None

    @property
    def door(self) -> IODoor:
        return self._door

    def _mark_error(self) -> None:
        self._status = IOBoxStatus.ERROR

    def reload_parameters(self) -> None:
        config = load_config_file(c.CONFIG_PATH)
        io_config = config.get("robot.io", None)

        if io_config is None:
            raise ConfigError("robot.io not found in config")

        self._params = io_config
        self._door.reload_parameters(io_config)

        self._logger.info("IO parameters reloaded from config.json")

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
                ("configure_curtain", self._configure_curtain),
            )
        )
        for label, step in steps:
            try:
                await step()
            except Exception as e:
                self._logger.warning("init iobox %s failed: %s", label, e, exc_info=e)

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
                self._logger.warning("init door config failed: %s", e, exc_info=e)
        else:
            self._logger.info("Door motor disabled via config")

        if isinstance(self._scale, ScaleManager):
            self._scale.set_bus_ready(scale_bus_ready)
            if self._scale.ready is True:
                self._emit_init("scale", "ready")
            else:
                self._emit_init("scale", "failed", code="scale_bus_disconnected")
        else:
            self._logger.info("Scale disabled via config")

        if self._status is not IOBoxStatus.ERROR:
            self._status = IOBoxStatus.IDLE

        if isolate is True:
            await self._safe_post_configure(home_on_init=home_on_init)
        else:
            if home_on_init is True:
                await self._door.home()
            await self._door.refresh_state()
            await self._configure_curtain()

    async def _configure_curtain(self) -> None:
        curtain_cfg = getattr(self._params, "curtain", None)

        if curtain_cfg is None:
            self._logger.info("Curtain sensor configuration missing; skipping setup")
            return

        if not curtain_cfg.enabled:
            self._logger.info("Curtain sensor disabled via config")
            return

        self._emit_init("light_curtain", "configuring")
        try:
            poll_interval = curtain_cfg.poll_interval_s

            if self._gpio is None or self._gpio.has_pin("light_curtain") is False:
                raise ConfigError("Light curtain requires shared GPIO pin 'light_curtain'")

            curtain_input = self._gpio.input("light_curtain")
            curtain_sensor = CurtainSensor(input_device=curtain_input)
            curtain_monitor = CurtainMonitor(
                curtain_sensor,
                poll_interval=poll_interval,
                on_change=self._handle_curtain_change,
            )
            self._curtain_monitors = [curtain_monitor]
            await curtain_monitor.start()

            self._logger.info(
                "Curtain monitor started",
                extra={
                    "pin_name": "light_curtain",
                    "pin": curtain_input.pin,
                    "board": getattr(curtain_input, "board", None),
                    "poll_interval_s": poll_interval,
                    "shared_gpio": True,
                },
            )
            self._emit_init("light_curtain", "ready")
        except Exception:
            self._emit_init("light_curtain", "failed", code="light_curtain_start_failed")
            raise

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

    # Light curtain

    def _handle_curtain_change(self, state: bool | None) -> None:
        previous = self._curtain_state
        self._curtain_state = state

        if state:
            self._door.note_curtain_blocked()

        self._logger.debug(
            "Curtain state change",
            extra={
                "blocked": state,
                "previous": previous,
                "force_door_refresh": bool(state),
            },
        )

        if self._curtain_listener:
            try:
                self._curtain_listener(state)
            except Exception as exc:
                self._logger.warning("Curtain listener failed: %s", exc, exc_info=exc)

    def get_curtain_state(self) -> bool | None:
        return self._curtain_state

    def set_curtain_listener(self, listener) -> None:
        self._curtain_listener = listener

        if self._curtain_state is not None and self._curtain_listener:
            try:
                self._curtain_listener(self._curtain_state)
            except Exception as exc:
                self._logger.warning("Curtain listener failed: %s", exc, exc_info=exc)


    async def stop(self) -> None:
        errors = []

        try:
            await self._door.stop()
        except Exception as e:
            errors.append(f"Door motor stop failed: {e!s}")

        for curtain_monitor in list(self._curtain_monitors):
            try:
                await curtain_monitor.stop()
            except Exception as e:
                errors.append(f"Curtain monitor stop failed: {e!s}")

        self._curtain_monitors = []

        if errors:
            self._status = IOBoxStatus.ERROR
            raise IOBoxError("Stop errors: " + "; ".join(errors))

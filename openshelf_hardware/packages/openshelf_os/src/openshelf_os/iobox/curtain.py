import logging
from collections.abc import Callable

from hardware.curtain import CurtainMonitor, CurtainSensor

import openshelf_os.common as c
from openshelf_os.exceptions import ConfigError

LOG = logging.getLogger(__name__)

CURTAIN_PIN = "light_curtain"


class IOCurtain:
    """The IO box light curtain: its monitor, last known state and change listener."""

    def __init__(
        self,
        params: c.IOBlock,
        gpio=None,
        *,
        on_blocked: Callable[[], None],
        emit_init: Callable[..., None],
    ) -> None:
        self._params = params
        self._gpio = gpio
        # Runs before the listener each time the curtain blocks.
        self._on_blocked = on_blocked
        # IOBox._emit_init: reports startup progress for the "light_curtain" component.
        self._emit_init = emit_init
        self._monitor: CurtainMonitor | None = None
        # True blocked, False clear, None never read.
        self._blocked: bool | None = None
        self._listener: Callable[[bool | None], None] | None = None

    def reload_parameters(self, params: c.IOBlock) -> None:
        """Takes effect at the next configure(); a running monitor keeps its settings."""
        self._params = params

    async def configure(self) -> None:
        """Start monitoring the curtain, unless config leaves it out or disables it."""
        curtain_cfg = getattr(self._params, "curtain", None)

        if curtain_cfg is None:
            LOG.info("Curtain sensor configuration missing; skipping setup")
            return

        if not curtain_cfg.enabled:
            LOG.info("Curtain sensor disabled via config")
            return

        self._emit_init("light_curtain", "configuring")
        try:
            poll_interval = curtain_cfg.poll_interval_s

            if self._gpio is None or self._gpio.has_pin(CURTAIN_PIN) is False:
                raise ConfigError(
                    f"Light curtain requires shared GPIO pin '{CURTAIN_PIN}'"
                )

            curtain_input = self._gpio.input(CURTAIN_PIN)
            self._monitor = CurtainMonitor(
                CurtainSensor(input_device=curtain_input),
                poll_interval=poll_interval,
                on_change=self._handle_change,
            )
            await self._monitor.start()

            LOG.info(
                "Curtain monitor started",
                extra={
                    "pin_name": CURTAIN_PIN,
                    "pin": curtain_input.pin,
                    "board": getattr(curtain_input, "board", None),
                    "poll_interval_s": poll_interval,
                    "shared_gpio": True,
                },
            )
            self._emit_init("light_curtain", "ready")
        except Exception:
            self._emit_init(
                "light_curtain", "failed", code="light_curtain_start_failed"
            )
            raise

    def get_state(self) -> bool | None:
        """True blocked, False clear, None never read."""
        return self._blocked

    def set_listener(self, listener: Callable[[bool | None], None] | None) -> None:
        """Call `listener` on every change, and now if the state is already known."""
        self._listener = listener

        if self._blocked is not None:
            self._notify_listener()

    def _handle_change(self, blocked: bool | None) -> None:
        previous = self._blocked
        self._blocked = blocked

        if blocked:
            self._on_blocked()

        LOG.debug(
            "Curtain state change",
            extra={
                "blocked": blocked,
                "previous": previous,
                "force_door_refresh": bool(blocked),
            },
        )

        self._notify_listener()

    def _notify_listener(self) -> None:
        if self._listener is None:
            return
        try:
            self._listener(self._blocked)
        except Exception as exc:
            LOG.warning("Curtain listener failed: %s", exc, exc_info=exc)

    async def stop(self) -> None:
        monitor, self._monitor = self._monitor, None
        if monitor is not None:
            await monitor.stop()

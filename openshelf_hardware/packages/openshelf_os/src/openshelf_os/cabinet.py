"""Cabinet door latches and the door monitor that feeds the robot's safety guard.

The cabinet has a top and a bottom door, each with an electric latch (an unlock output)
and a door-closed switch (an input). Releasing pulses each unlock output in turn and then
returns it to passive, so the latches hold again as soon as the doors are shut.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hardware.gpio.types import DigitalInput, DigitalOutput, GpioEvent, GpioSubscription

from openshelf_os.exceptions import ConfigError

LOG = logging.getLogger(__name__).getChild("Cabinet")


@dataclass
class CabinetDoorLatch:
    """One cabinet door: its latch's unlock output and its door-closed switch."""

    unlock_output: DigitalOutput
    closed_input: DigitalInput

    def set_passive(self) -> None:
        """De-energize the unlock output so the latch holds the door once it is shut."""
        self.unlock_output.write(False)

    def release(self) -> None:
        """Energize the unlock output; the caller must return it to passive."""
        self.unlock_output.write(True)

    def is_closed(self) -> bool:
        """Return whether the door-closed switch reports the door shut."""
        return self.closed_input.read()

    def is_released(self) -> bool:
        """Return whether the unlock output is commanded on (not a sensed latch position)."""
        return self.unlock_output.read()


class Cabinet:
    """Top and bottom cabinet doors: latch release, door state and a debounced door monitor.

    Without GPIO or with any cabinet pin missing, the cabinet counts as unconfigured: the
    monitor does not start and the state and release methods raise `ConfigError`.
    """

    def __init__(self, *, gpio: Any = None, door_debounce_s: float = 0.05) -> None:
        """Hold the GPIO manager; pins are resolved lazily on first use.

        `door_debounce_s` is how long a door change must persist before listeners hear
        of it; 0 reports every change at once.
        """
        self._gpio = gpio
        self._door_latches: dict[str, CabinetDoorLatch] = {}
        self._door_listener: Callable[[dict[str, bool]], None] | None = None
        self._door_state: dict[str, bool] | None = None
        self._door_candidate_state: dict[str, bool] | None = None
        self._door_subscriptions: list[GpioSubscription] = []
        self._door_monitor_task: asyncio.Task | None = None
        self._door_debounce_task: asyncio.Task | None = None
        self._door_poll_interval_s = 0.05
        self._door_debounce_s = door_debounce_s
        self._release_pulse_s = 0.25

    async def configure(self) -> None:
        """Start the door monitor, or do nothing when the cabinet is not configured.

        Records the current door state, subscribes to door-switch edges and starts a
        polling task. Polling always runs, so a failed subscription only costs latency.
        """
        try:
            self._require_door_latches()
        except ConfigError:
            LOG.debug("Cabinet door monitor disabled: GPIO is not configured")
            return
        self._handle_door_state(self.get_door_state())

        self._door_subscriptions = []
        try:
            for door_latch in self._door_latches.values():
                self._door_subscriptions.append(
                    door_latch.closed_input.subscribe(self._did_change_door_input)
                )
        except Exception:
            self._close_door_subscriptions()
            LOG.warning(
                "Cabinet door subscription failed; continuing with polling",
                exc_info=True,
            )

        self._door_monitor_task = asyncio.create_task(
            self._monitor_doors(),
            name="cabinet-door-monitor",
        )
        LOG.info(
            "Cabinet door monitor started",
            extra={
                "subscription_count": len(self._door_subscriptions),
                "poll_interval_s": self._door_poll_interval_s,
                "polling_enabled": True,
            },
        )

    async def stop(self) -> None:
        """Stop the door monitor: close subscriptions and cancel the debounce and poll tasks."""
        self._close_door_subscriptions()
        await self._cancel_door_debounce()

        if self._door_monitor_task is None:
            return

        self._door_monitor_task.cancel()
        try:
            await self._door_monitor_task
        except asyncio.CancelledError:
            pass
        self._door_monitor_task = None

    def set_door_listener(self, listener: Callable[[dict[str, bool]], None]) -> None:
        """Send every debounced door state change to `listener`.

        A known current state is sent at once, so a late listener does not wait for the
        next change. Exceptions from the listener are logged and never stop the monitor.
        """
        self._door_listener = listener

        if self._door_state is not None:
            self._emit_door_state(self._door_state)

    def is_configured(self) -> bool:
        """Return whether GPIO and all four cabinet pins are available."""
        try:
            self._require_door_latches()
        except ConfigError:
            return False

        return True

    def _require_door_latches(self) -> dict[str, CabinetDoorLatch]:
        """Return the `top` and `bottom` latches, building them from GPIO on first call.

        Raises `ConfigError` when GPIO is absent or any cabinet pin is missing.
        """
        if self._door_latches:
            return self._door_latches

        if self._gpio is None:
            raise ConfigError("Cabinet GPIO is not configured")

        latch_specs = {
            "top": ("cabinet_top_unlock", "cabinet_top_closed"),
            "bottom": ("cabinet_bot_unlock", "cabinet_bot_closed"),
        }

        missing = [
            pin_name
            for names in latch_specs.values()
            for pin_name in names
            if self._gpio.has_pin(pin_name) is False
        ]
        if missing:
            raise ConfigError(
                "Cabinet GPIO pins are not configured: " + ", ".join(missing)
            )

        self._door_latches = {
            name: CabinetDoorLatch(
                unlock_output=self._gpio.output(unlock_name),
                closed_input=self._gpio.input(closed_name),
            )
            for name, (unlock_name, closed_name) in latch_specs.items()
        }
        return self._door_latches

    def get_door_state(self) -> dict[str, bool]:
        """Read both door switches now; `open` is true when either door is open."""
        door_latches = self._require_door_latches()
        top_closed = door_latches["top"].is_closed()
        bottom_closed = door_latches["bottom"].is_closed()
        return {
            "top_closed": top_closed,
            "bottom_closed": bottom_closed,
            "closed": top_closed and bottom_closed,
            "top_open": top_closed is False,
            "bottom_open": bottom_closed is False,
            "open": top_closed is False or bottom_closed is False,
        }

    def get_latch_state(self) -> dict[str, bool]:
        """Report the latch outputs and whether each latch is engaged.

        `released` reflects the commanded unlock outputs. There is no latch sensor, so
        `engaged` is inferred from the door-closed switches.
        """
        door_latches = self._require_door_latches()
        top_released = door_latches["top"].is_released()
        bottom_released = door_latches["bottom"].is_released()
        top_engaged = door_latches["top"].is_closed()
        bottom_engaged = door_latches["bottom"].is_closed()
        return {
            "top_released": top_released,
            "bottom_released": bottom_released,
            "released": top_released or bottom_released,
            "top_engaged": top_engaged,
            "bottom_engaged": bottom_engaged,
            "engaged": top_engaged and bottom_engaged,
        }

    def get_status(self) -> dict[str, dict[str, bool]]:
        """Return the door and latch state as `{"doors": ..., "latches": ...}`."""
        return {"doors": self.get_door_state(), "latches": self.get_latch_state()}

    async def set_passive(self) -> dict[str, dict[str, bool]]:
        """Return both latches to passive (locking) and report the resulting status."""
        self._set_latches_passive(self._require_door_latches())
        return self.get_status()

    async def release(self) -> dict[str, dict[str, bool]]:
        """Pulse each latch open in turn, top then bottom, and report the status.

        Each pulse lasts `_release_pulse_s` and ends before the next begins, so the two
        latches never draw current at the same time. Every latch is returned to passive
        however the release ends: cancelled, or cut short by a failed write.
        """
        door_latches = self._require_door_latches()
        try:
            for door_latch in door_latches.values():
                door_latch.release()
                await asyncio.sleep(self._release_pulse_s)
                door_latch.set_passive()
        finally:
            self._set_latches_passive(door_latches)
        return self.get_status()

    def _set_latches_passive(self, door_latches: dict[str, CabinetDoorLatch]) -> None:
        """Return every latch to passive, even when an earlier one fails.

        Each failure is logged; the first is raised once every latch has been tried.
        """
        first_error: Exception | None = None
        for name, door_latch in door_latches.items():
            try:
                door_latch.set_passive()
            except Exception as exc:
                LOG.error(
                    "Cabinet %s latch did not return to passive", name, exc_info=exc
                )
                if first_error is None:
                    first_error = exc
        # If either latch fails, raise the first error after both have been tried.
        if first_error is not None:
            raise first_error

    def _did_change_door_input(self, event: GpioEvent) -> None:
        """Handle a door-switch edge by re-reading both doors through the debounce."""
        del event
        self._handle_door_state(self.get_door_state(), debounce=True)

    def _handle_door_state(
        self, state: dict[str, bool], *, debounce: bool = False
    ) -> None:
        """Take a freshly read door state, applying it at once or after the debounce.

        A reading equal to the current state drops any pending change, so a switch that
        bounces back is never reported.
        """
        if state == self._door_state:
            self._door_candidate_state = None
            self._cancel_door_debounce_soon()
            return

        if debounce is True and self._door_debounce_s > 0:
            self._schedule_door_debounce(state)
            return

        self._apply_door_state(state)

    def _apply_door_state(self, state: dict[str, bool]) -> None:
        """Record `state` as the current door state and notify the listener if it changed."""
        if state == self._door_state:
            return

        previous = self._door_state
        self._door_state = state
        self._door_candidate_state = None
        LOG.debug(
            "Cabinet door state change",
            extra={"state": state, "previous": previous},
        )
        self._emit_door_state(state)

    def _schedule_door_debounce(self, state: dict[str, bool]) -> None:
        """Start the debounce for `state`, replacing any pending one for a different state."""
        if state == self._door_candidate_state:
            return

        self._door_candidate_state = state
        self._cancel_door_debounce_soon()
        self._door_debounce_task = asyncio.create_task(
            self._apply_door_state_after_debounce(state),
            name="cabinet-door-debounce",
        )

    async def _apply_door_state_after_debounce(self, state: dict[str, bool]) -> None:
        """Wait out the debounce, then apply `state` only if the doors still read the same."""
        task = asyncio.current_task()
        try:
            await asyncio.sleep(self._door_debounce_s)
            if self.get_door_state() != state:
                return
            self._apply_door_state(state)
        finally:
            if self._door_debounce_task is task:
                self._door_debounce_task = None
                self._door_candidate_state = None

    def _cancel_door_debounce_soon(self) -> None:
        """Cancel the pending debounce without waiting, for use from synchronous callbacks."""
        if self._door_debounce_task is None:
            return

        self._door_debounce_task.cancel()
        self._door_debounce_task = None

    async def _cancel_door_debounce(self) -> None:
        """Cancel the pending debounce and wait for it to finish."""
        task = self._door_debounce_task
        self._door_debounce_task = None
        self._door_candidate_state = None

        if task is None:
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _emit_door_state(self, state: dict[str, bool]) -> None:
        """Pass `state` to the listener, logging rather than raising its exceptions."""
        if self._door_listener is None:
            return

        try:
            self._door_listener(state)
        except Exception as exc:
            LOG.warning("Cabinet door listener failed: %s", exc, exc_info=exc)

    async def _monitor_doors(self) -> None:
        """Poll the door switches until cancelled, as a backstop for missed edges.

        A run of read failures is logged once, along with the recovery that ends it.
        """
        poll_failed = False

        while True:
            await asyncio.sleep(self._door_poll_interval_s)

            try:
                self._handle_door_state(self.get_door_state(), debounce=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - hardware dependent
                if poll_failed is False:
                    LOG.warning(
                        "Cabinet door poll failed; will retry: %s",
                        exc,
                        exc_info=True,
                    )
                poll_failed = True
            else:
                if poll_failed is True:
                    LOG.info("Cabinet door polling recovered")
                poll_failed = False

    def _close_door_subscriptions(self) -> None:
        """Close every door-switch subscription; one failure does not stop the rest."""
        for subscription in self._door_subscriptions:
            try:
                subscription.close()
            except Exception as exc:
                LOG.warning("Cabinet door subscription close failed", exc_info=exc)
        self._door_subscriptions = []

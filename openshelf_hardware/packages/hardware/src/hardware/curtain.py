from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from hardware.gpio import DigitalInput, GpioEvent, GpioSubscription

logger = logging.getLogger(__name__).getChild("curtain")


class MotionSafetyInterlock:
    def __init__(self) -> None:
        self._clear = asyncio.Event()
        self._clear.set()
        self.blocked = False
        self._held_total_s = 0.0
        self._blocked_since: Optional[float] = None

    def block(self) -> None:
        if self._blocked_since is None:
            self._blocked_since = time.monotonic()
        self.blocked = True
        self._clear.clear()

    def unblock(self) -> None:
        if self._blocked_since is not None:
            self._held_total_s += time.monotonic() - self._blocked_since
            self._blocked_since = None
        self.blocked = False
        self._clear.set()

    def blocked_for_s(self) -> Optional[float]:
        """Time since the current block began, or None while clear."""
        if self._blocked_since is None:
            return None
        return time.monotonic() - self._blocked_since

    def held_seconds(self) -> float:
        """Total time spent blocked, so motion deadlines can leave out time a guard held them."""
        if self._blocked_since is None:
            return self._held_total_s
        return self._held_total_s + time.monotonic() - self._blocked_since

    async def wait_clear(self) -> None:
        if self._clear.is_set():
            return
        # A cancelled task's cleanup must not park here: nothing would wake it, and the
        # canceller awaiting it (startup home, e-stop terminalization) would hang with it.
        task = asyncio.current_task()
        if task is not None and task.cancelling() > 0:
            raise asyncio.CancelledError
        await self._clear.wait()



class CurtainSensor:
    def __init__(self, *, input_device: DigitalInput) -> None:
        self._input = input_device
        self.pin = input_device.pin

    def read(self) -> bool:
        return self._input.read()

    def subscribe(self, on_change: Callable[[bool], None]) -> GpioSubscription:
        def did_change(event: GpioEvent) -> None:
            on_change(event.value)

        return self._input.subscribe(did_change)


class CurtainMonitor:
    def __init__(
        self,
        sensor: CurtainSensor,
        *,
        poll_interval: float = 0.01,
        on_change,
    ) -> None:
        self._sensor = sensor
        self._poll_interval = poll_interval
        self._on_change = on_change
        self._task: Optional[asyncio.Task] = None
        self._subscription: GpioSubscription | None = None
        self._last: Optional[bool] = None

    async def start(self) -> None:
        if self._task or self._subscription:
            return

        self._last = self._sensor.read()
        self._on_change(self._last)

        try:
            self._subscription = self._sensor.subscribe(self._handle_interrupt_change)
        except Exception:
            logger.warning(
                "Curtain interrupt subscription failed; continuing with polling",
                extra={"pin": getattr(self._sensor, "pin", None)},
                exc_info=True,
            )

        # Keep polling even when interrupt subscription succeeds. GPIO expander
        # interrupts are an optimization for low-latency updates, not a reliable
        # source of truth: a missed/shared INT edge must not leave the safety
        # state frozen at its startup value.
        self._task = asyncio.create_task(self._run(), name="curtain-monitor")

        logger.info(
            "Curtain monitor started",
            extra={
                "pin": getattr(self._sensor, "pin", None),
                "poll_interval_s": self._poll_interval,
                "initial_blocked": self._last,
                "subscription_enabled": self._subscription is not None,
                "polling_enabled": self._task is not None,
            },
        )

    async def stop(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None

        if self._task:
            self._task.cancel()

            try:
                await self._task
            except asyncio.CancelledError:
                pass

            self._task = None

        logger.info(
            "Curtain monitor stopped",
            extra={"pin": getattr(self._sensor, "pin", None)},
        )

    def _handle_interrupt_change(self, state: bool) -> None:
        self._handle_change(state, source="interrupt")

    def _handle_change(self, state: bool, *, source: str) -> None:
        if state == self._last:
            return

        previous = self._last
        self._last = state
        logger.info(
            "Curtain state changed",
            extra={
                "blocked": state,
                "previous": previous,
                "source": source,
                "pin": getattr(self._sensor, "pin", None),
            },
        )
        self._on_change(state)

    async def _run(self) -> None:
        poll_failed = False

        while True:
            await asyncio.sleep(self._poll_interval)

            try:
                state = self._sensor.read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - hardware dependent
                if poll_failed is False:
                    logger.warning(
                        "Curtain poll failed; will retry",
                        extra={"error": str(exc), "pin": getattr(self._sensor, "pin", None)},
                        exc_info=True,
                    )
                poll_failed = True
            else:
                if poll_failed is True:
                    logger.info(
                        "Curtain polling recovered",
                        extra={"pin": getattr(self._sensor, "pin", None)},
                    )
                poll_failed = False
                self._handle_change(state, source="poll")

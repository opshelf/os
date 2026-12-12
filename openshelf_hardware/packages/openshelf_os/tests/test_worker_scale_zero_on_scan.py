"""A barcode scan zeroes the IO box scale before the item goes in, without risking the scan."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openshelf_os.robot.worker import RobotWorker


class ScanSource:
    """Stands in for the barcode service: yields the given codes, then ends."""

    def __init__(self, codes: list[str]) -> None:
        self._codes = list(codes)

    def __aiter__(self) -> ScanSource:
        return self

    async def __anext__(self) -> str:
        if not self._codes:
            raise StopAsyncIteration
        return self._codes.pop(0)


async def _scan(
    codes: list[str], *, busy: bool = False, start_fails: bool = False
) -> tuple[list[str], AsyncMock]:
    RobotWorker._instance = None
    zero = AsyncMock(return_value="zeroed")
    robot = SimpleNamespace(
        scale_manager=SimpleNamespace(enabled=True, zero_if_empty=zero)
    )
    worker = RobotWorker(robot)  # type: ignore[arg-type]
    if busy is True:
        worker._current_command = SimpleNamespace(command="retrieve_item")
    if start_fails is True:
        worker._start_scale_zero_on_scan = lambda: (_ for _ in ()).throw(
            RuntimeError("scale gone")
        )
    events = await worker.subscribe_events()
    worker._barcode = ScanSource(codes)  # type: ignore[assignment]
    try:
        await worker._run_barcode_bridge()
        await asyncio.gather(*worker._background_tasks)
        published = []
        while not events.empty():
            event = json.loads(events.get_nowait())
            if event.get("kind") == "label_scanned":
                published.append(event["payload"])
        return published, zero
    finally:
        RobotWorker._instance = None


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_a_scan_zeroes_the_scale_only_while_the_robot_is_idle(busy: bool) -> None:
    # While a command runs or waits, the tool may be in the IO box or about to be.
    published, zero = await _scan(["880000000001"], busy=busy)

    assert published == ["880000000001"]
    assert zero.await_count == (0 if busy else 1)


@pytest.mark.asyncio
async def test_a_scale_zero_that_cannot_start_never_stops_the_scanner() -> None:
    published, _ = await _scan(["880000000001", "880000000002"], start_fails=True)

    assert published == ["880000000001", "880000000002"]

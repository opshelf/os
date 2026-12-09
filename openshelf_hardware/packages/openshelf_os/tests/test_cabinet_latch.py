import asyncio
from types import SimpleNamespace

import pytest
from openshelf_os.cabinet import Cabinet


class Pin:
    def __init__(
        self, value: bool = False, *, fail_writing: bool | None = None
    ) -> None:
        self.value = value
        self.fail_writing = fail_writing

    def read(self) -> bool:
        return self.value

    def write(self, value: bool) -> None:
        if value == self.fail_writing:
            raise OSError("I2C write failed")
        self.value = value


def make_cabinet(**pins: Pin) -> Cabinet:
    all_pins = {
        "cabinet_top_closed": Pin(True),
        "cabinet_bot_closed": Pin(True),
        "cabinet_top_unlock": Pin(),
        "cabinet_bot_unlock": Pin(),
        **pins,
    }
    gpio = SimpleNamespace(
        has_pin=lambda name: name in all_pins,
        input=all_pins.__getitem__,
        output=all_pins.__getitem__,
    )
    cabinet = Cabinet(gpio=gpio)
    cabinet._release_pulse_s = 0
    return cabinet


async def test_release_never_energizes_both_latches_at_once() -> None:
    top, bottom = Pin(), Pin()
    pulsed: list[str] = []

    def recording(name: str, pin: Pin):
        def write(value: bool) -> None:
            pin.value = value
            assert not (top.value and bottom.value), "both latches energized together"
            if value:
                pulsed.append(name)

        return write

    top.write = recording("top", top)
    bottom.write = recording("bottom", bottom)
    cabinet = make_cabinet(cabinet_top_unlock=top, cabinet_bot_unlock=bottom)

    await cabinet.release()

    assert pulsed == ["top", "bottom"]
    assert top.value is False and bottom.value is False


async def test_cancelled_release_returns_the_energized_latch_to_passive() -> None:
    top = Pin()
    cabinet = make_cabinet(cabinet_top_unlock=top)
    cabinet._release_pulse_s = 10
    task = asyncio.create_task(cabinet.release())
    await asyncio.sleep(0)
    assert top.value is True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert top.value is False


async def test_failed_passive_write_still_returns_the_other_latch_to_passive() -> None:
    bottom = Pin(True)
    cabinet = make_cabinet(
        cabinet_top_unlock=Pin(True, fail_writing=False), cabinet_bot_unlock=bottom
    )

    with pytest.raises(OSError):
        await cabinet.set_passive()

    assert bottom.value is False

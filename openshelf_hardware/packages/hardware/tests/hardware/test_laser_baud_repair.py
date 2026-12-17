"""The laser repair retunes a port the motors can share, so every way out of it must give the port back."""
import asyncio
import os
import pty
import select
import termios
import threading
import time

import pytest
from pymodbus.framer import FramerRTU

from hardware import laser as laser_module
from hardware.controller import SharedModbusController
from hardware.exceptions import LaserNotFoundError, LaserNotRecognizedError
from hardware.laser import LaserSensor

PORT_BAUD = 115200
DRIVE_ID = 2
LASER_ID = 1
SPEEDS = {termios.B9600: 9600, termios.B19200: 19200, termios.B57600: 57600, termios.B115200: 115200}


def _rtu(payload: bytes) -> bytes:
    return payload + FramerRTU.compute_CRC(payload).to_bytes(2, "big")


class FakeBus:
    """A drive at the port's rate and a laser at its own, each deaf to frames sent at another."""

    def __init__(self, laser_baud: int | None, saved_baud: int) -> None:
        self.laser_baud = laser_baud
        self.saved_baud = saved_baud
        self.writes: list[bytes] = []
        self.heard_by_laser = threading.Event()
        self.is_laser_mute = False
        self._is_closing = threading.Event()
        self._master, self._slave = pty.openpty()
        self.port = os.ttyname(self._slave)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def baud(self) -> int | None:
        return SPEEDS.get(termios.tcgetattr(self._slave)[5])

    def _serve(self) -> None:
        # Polled: closing a pty blocks on macOS while another thread reads it.
        while self._is_closing.is_set() is False:
            if not select.select([self._master], [], [], 0.02)[0]:
                continue
            frame = os.read(self._master, 256)
            reply = self._reply(frame, self.baud())
            if reply is not None:
                os.write(self._master, _rtu(reply))

    def _reply(self, frame: bytes, baud: int | None) -> bytes | None:
        unit, function = frame[0], frame[1]
        if unit == DRIVE_ID and baud == PORT_BAUD:
            return bytes([unit, 3, 2, 0, 7])
        if unit != LASER_ID or baud != self.laser_baud:
            return None
        self.heard_by_laser.set()
        if self.is_laser_mute is True:
            return None
        if function == 0x10:
            self.writes.append(frame)
            self.saved_baud = int.from_bytes(frame[7:11], "big")
            return frame[:6]
        return bytes([unit, 3, 4]) + self.saved_baud.to_bytes(4, "big")

    def close(self) -> None:
        self._is_closing.set()
        self._thread.join()
        os.close(self._master)
        os.close(self._slave)


@pytest.fixture
async def make_bus(monkeypatch):
    monkeypatch.setattr(laser_module, "BAUD_RATES", (9600, 115200, 19200, 57600))
    monkeypatch.setattr(laser_module, "BAUD_PROBE_TIMEOUT_S", 0.05)
    opened = []

    async def make(laser_baud: int | None, saved_baud: int):
        bus = FakeBus(laser_baud, saved_baud)
        controller = SharedModbusController(bus.port, PORT_BAUD, timeout=1.0)
        await controller.connect()
        opened.append((bus, controller))
        return bus, controller, LaserSensor(controller, LASER_ID, 3, 0, 2, 1, 0.01)

    yield make
    for bus, controller in opened:
        await controller.close()
        bus.close()


async def _assert_drive_reachable(bus: FakeBus, controller: SharedModbusController) -> None:
    assert bus.baud() == PORT_BAUD
    assert await controller.read_holding_registers(DRIVE_ID, 0x1003) == 7
    assert (controller.client.ctx.retries, controller.client.ctx.comm_params.timeout_connect) == (3, 1.0)


@pytest.mark.parametrize("saved_baud", [9600, 115200])
async def test_a_laser_at_another_rate_gets_the_port_rate_and_the_drives_come_back(make_bus, saved_baud):
    # 115200 already in the register is lb4a-7: its buttons showed the rate without saving it.
    bus, controller, laser = await make_bus(9600, saved_baud)

    result = await laser.repair_baudrate()

    assert (result.found_baudrate, result.needs_power_cycle) == (9600, True)
    assert [frame[:11] for frame in bus.writes] == [bytes.fromhex("0110000e0002040001c200")]
    await _assert_drive_reachable(bus, controller)


async def test_a_healthy_laser_is_not_written(make_bus):
    bus, controller, laser = await make_bus(115200, 115200)

    result = await laser.repair_baudrate()

    assert result.needs_power_cycle is False
    assert bus.writes == []
    await _assert_drive_reachable(bus, controller)


async def test_another_device_at_the_laser_id_is_never_written(make_bus):
    bus, controller, laser = await make_bus(115200, 4242)

    with pytest.raises(LaserNotRecognizedError):
        await laser.repair_baudrate()

    assert bus.writes == []
    await _assert_drive_reachable(bus, controller)


async def test_a_silent_laser_leaves_the_port_open_at_its_own_rate(make_bus):
    # Two passes over four rates outlast pymodbus's unanswered-request limit, which closes the port.
    bus, controller, laser = await make_bus(None, 9600)
    client = controller.client

    with pytest.raises(LaserNotFoundError):
        await laser.repair_baudrate()

    assert controller.client is client and client.connected is True
    await _assert_drive_reachable(bus, controller)


async def test_an_emergency_stop_mid_repair_gets_the_port_back_at_its_own_rate(make_bus, monkeypatch):
    # An e-stop cancels the repair; the drive stop queued behind it must reach the drives.
    monkeypatch.setattr(laser_module, "BAUD_PROBE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(laser_module, "BAUD_RATES", (9600,))
    bus, controller, laser = await make_bus(9600, 9600)
    bus.is_laser_mute = True
    # Go straight to the foreign rate: the first probe is at the port's own.
    original = controller.baudrate
    controller.baudrate = 9600
    repair = asyncio.create_task(laser.repair_baudrate())
    while bus.heard_by_laser.is_set() is False:
        await asyncio.sleep(0.01)
    controller.baudrate = original
    stop = asyncio.create_task(controller.read_holding_registers(DRIVE_ID, 0x1003))
    await asyncio.sleep(0)

    started = time.monotonic()
    repair.cancel()
    with pytest.raises(asyncio.CancelledError):
        await repair

    assert await stop == 7
    assert time.monotonic() - started < 1.0
    await _assert_drive_reachable(bus, controller)

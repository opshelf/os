from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional
from hardware.controller import BaudSession, SharedModbusController
from hardware.exceptions import LaserNotFoundError, LaserNotRecognizedError, ModbusError

logger = logging.getLogger(__name__).getChild("laser")

# W9308 baud rate: 32 bits, high word first, plain value (115200 = 0x0001C200). The vendor manual
# was not available; this was measured on lb4a-6 and lb4a-7 on 2026-12-17. The register changes at
# once, but the sensor keeps talking at its old rate until it is powered off and on.
BAUD_RATE_REGISTER = 0x000E
# 9600 first: it is the rate a sensor that lost its setting came back at.
BAUD_RATES = (9600, 115200, 19200, 38400, 57600, 4800, 2400, 230400, 460800, 921600)
BAUD_PROBE_TIMEOUT_S = 0.3
BAUD_PROBE_PASSES = 2


@dataclass(frozen=True)
class LaserBaudRepair:
    """What a repair found and did. `needs_power_cycle`: saved, but not in use until then."""

    found_baudrate: int
    target_baudrate: int
    needs_power_cycle: bool


class LaserSensor:
    def __init__(
        self,
        modbus_controller: SharedModbusController,
        device_id: int,
        read_function_code: int,
        register_address: int,
        register_count: int,
        distance_register_index: int,
        distance_scale_mm: float,
    ) -> None:
        if register_count <= 0:
            raise ValueError("register_count must be greater than zero")

        if distance_register_index < 0 or distance_register_index >= register_count:
            raise ValueError("distance_register_index must be within register_count")

        if distance_scale_mm <= 0:
            raise ValueError("distance_scale_mm must be greater than zero")

        if read_function_code not in (3, 4):
            raise ValueError("read_function_code must be 3 or 4")

        self.modbus_controller = modbus_controller
        self.device_id = device_id
        self.read_function_code = read_function_code
        self.register_address = register_address
        self.register_count = register_count
        self.distance_register_index = distance_register_index
        self.distance_scale_mm = distance_scale_mm

    async def read_registers(self, *, timeout_s: Optional[float] = None) -> tuple[int, ...]:
        if timeout_s is not None:
            # One transaction with no retries, so a silent sensor fails inside timeout_s
            # instead of holding the shared port lock through the client's retry loop.
            registers = await self.modbus_controller.read_register_block(
                unit_id=self.device_id,
                address=self.register_address,
                count=self.register_count,
                function_code=self.read_function_code,
                attempts=1,
                modbus_retries=0,
                modbus_timeout_s=float(timeout_s),
            )
        elif self.read_function_code == 4:
            registers = await self.modbus_controller.read_input_register_block(
                unit_id=self.device_id,
                address=self.register_address,
                count=self.register_count,
            )
        else:
            registers = await self.modbus_controller.read_holding_register_block(
                unit_id=self.device_id,
                address=self.register_address,
                count=self.register_count,
            )

        logger.debug(
            "Laser registers read",
            extra={
                "unit_id": self.device_id,
                "function_code": self.read_function_code,
                "register_address": self.register_address,
                "register_count": self.register_count,
                "registers": list(registers),
            },
        )

        return registers

    async def read_distance_mm(self, *, timeout_s: Optional[float] = None) -> float:
        """Read one distance; `timeout_s` bounds it to a single transaction with no retries."""
        registers = await self.read_registers(timeout_s=timeout_s)
        raw_distance = registers[self.distance_register_index]
        distance_mm = float(raw_distance) * self.distance_scale_mm

        logger.debug(
            "Laser distance read",
            extra={
                "unit_id": self.device_id,
                "raw_distance": raw_distance,
                "distance_mm": distance_mm,
            },
        )

        return distance_mm

    async def initialize(self) -> float:
        distance_mm = await self.read_distance_mm()

        logger.info(
            "Laser sensor initialized",
            extra={
                "unit_id": self.device_id,
                "distance_mm": distance_mm,
            },
        )

        return distance_mm

    async def repair_baudrate(self) -> LaserBaudRepair:
        """Find the sensor at whatever baud rate it uses and save the port's own rate to it.

        Takes the port away from every other device for up to a few seconds; see
        `SharedModbusController.baud_session`.
        """
        target = self.modbus_controller.baudrate
        async with self.modbus_controller.baud_session(
            self.device_id, timeout_s=BAUD_PROBE_TIMEOUT_S
        ) as session:
            found, saved = await self._find_baudrate(session, target)
            if found != target or saved != target:
                # Written even when the register already reads the target: lb4a-7 showed 115200
                # after its buttons set it, then came back at 9600. Only this write survived.
                await session.write_registers(BAUD_RATE_REGISTER, (target >> 16, target & 0xFFFF))
                if await self._read_saved_baudrate(session) != target:
                    raise ModbusError(f"Laser unit {self.device_id} did not keep baud rate {target}")

        logger.info(
            "Laser baud rate repaired",
            extra={"unit_id": self.device_id, "found_baudrate": found, "saved_baudrate": saved, "target_baudrate": target},
        )
        return LaserBaudRepair(found, target, needs_power_cycle=found != target)

    async def _find_baudrate(self, session: BaudSession, target: int) -> tuple[int, int]:
        """The rate the sensor talks at and the one saved in it."""
        for _ in range(BAUD_PROBE_PASSES):
            for baudrate in dict.fromkeys((target, *BAUD_RATES)):
                try:
                    session.set_baudrate(baudrate)
                except (OSError, ValueError) as exc:
                    logger.warning("Serial port cannot run at %s baud", baudrate, exc_info=exc)
                    continue
                try:
                    return baudrate, await self._read_saved_baudrate(session)
                except ModbusError:
                    continue
        raise LaserNotFoundError(f"Laser unit {self.device_id} answered at no baud rate")

    async def _read_saved_baudrate(self, session: BaudSession) -> int:
        words = await session.read_registers(BAUD_RATE_REGISTER, 2)
        saved = None if words is None else (words[0] << 16) | words[1]
        if saved not in BAUD_RATES:
            # Another device can hold this unit id (a drive at its factory id): never write to it.
            raise LaserNotRecognizedError(
                f"Unit {self.device_id} holds {saved} in register {BAUD_RATE_REGISTER}, not a baud rate"
            )
        return saved

import asyncio
import collections
import contextlib
import contextvars
import logging
import time
import pymodbus

from typing import Any, Awaitable, Callable, Optional, Sequence, TypeVar
from pymodbus.client import AsyncModbusSerialClient
from pymodbus.exceptions import ModbusException, ModbusIOException

from .exceptions import (
    ModbusError, ModbusTimeoutError, ModbusConnectionError
)

logger = logging.getLogger(__name__).getChild("controller")

T = TypeVar("T")

TRANSIENT_MODBUS_ERRORS = (
    ModbusIOException,
    ModbusConnectionError,
    ModbusTimeoutError,
    ModbusException,
    asyncio.TimeoutError,
)


# Set around a frame that must not queue behind routine traffic (a motor stop): it takes the
# port ahead of every waiting transaction. It cannot pre-empt the one already on the wire.
port_priority: contextvars.ContextVar[bool] = contextvars.ContextVar("modbus_port_priority", default=False)
# Set around transactions that must fail fast rather than wait out the retry loop (supervision
# reads, and the stop after a trip): each read or write in the scope is one transaction, no
# retries, with this response timeout.
transaction_bound_s: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "modbus_transaction_bound_s", default=None
)


# Quiet time before the port's own baud rate returns: longer than a laser reply at 2400 baud.
BAUD_SETTLE_S = 0.05


@contextlib.contextmanager
def bounded_transactions(timeout_s: float):
    token = transaction_bound_s.set(timeout_s)
    try:
        yield
    finally:
        transaction_bound_s.reset(token)


class _PortLock:
    """asyncio.Lock that hands the port to priority waiters before queued ones."""

    def __init__(self) -> None:
        self._locked = False
        self._waiters: collections.deque[asyncio.Future[None]] = collections.deque()
        self._priority_waiters: collections.deque[asyncio.Future[None]] = collections.deque()

    def locked(self) -> bool:
        return self._locked

    async def acquire(self, *, priority: bool = False) -> None:
        if self._locked is False and not self._waiters and not self._priority_waiters:
            self._locked = True
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue = self._priority_waiters if priority else self._waiters
        queue.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # Handed the port just as it was cancelled: pass it on.
                self.release()
            else:
                with contextlib.suppress(ValueError):
                    queue.remove(waiter)
            raise

    def release(self) -> None:
        for queue in (self._priority_waiters, self._waiters):
            while queue:
                waiter = queue.popleft()
                if waiter.done() is False:
                    waiter.set_result(None)
                    return
        self._locked = False


class BaudSession:
    """Single, unretried transactions with one unit while the caller holds the port.

    Only `SharedModbusController.baud_session` builds one: it owns the port lock and puts the
    port's own baud rate back when the session ends.
    """

    def __init__(self, client: AsyncModbusSerialClient, unit_id: int) -> None:
        self._client = client
        self._unit_id = unit_id

    def set_baudrate(self, baudrate: int) -> None:
        # Retuned in place, not reopened: callers check `connected` before they queue for the
        # port, so closing it would fail a motor stop instead of making it wait its turn.
        self._client.ctx.transport.sync_serial.baudrate = baudrate

    async def _transact(self, request: Awaitable[Any]) -> Any:
        # pymodbus closes the port after a run of unanswered requests, and a search is one.
        self._client.ctx.count_until_disconnect = self._client.ctx.max_until_disconnect
        try:
            return await request
        except ModbusException as exc:
            if isinstance(exc.__cause__, asyncio.CancelledError):
                raise exc.__cause__
            raise ModbusError(f"No answer from unit {self._unit_id}: {exc}") from exc

    async def read_registers(self, address: int, count: int) -> Optional[tuple[int, ...]]:
        """The registers, or None when the unit answered with anything else. Raises ModbusError
        when it did not answer."""
        result = await self._transact(
            self._client.read_holding_registers(address=address, count=count, device_id=self._unit_id)
        )
        registers = getattr(result, "registers", None)
        if result.isError() or registers is None or len(registers) != count:
            return None
        return tuple(int(value) for value in registers)

    async def write_registers(self, address: int, values: Sequence[int]) -> None:
        result = await self._transact(
            self._client.write_registers(address=address, values=list(values), device_id=self._unit_id)
        )
        if result.isError():
            raise ModbusError(f"Write error to unit {self._unit_id}, register {address}: {result}")


class SharedModbusController:
    port: str
    baudrate: int
    timeout: float
    parity: str
    client: Optional[AsyncModbusSerialClient]
    lock: _PortLock

    def __init__(self, port: str, baudrate: int, parity: str = "N", timeout: float = 2.0) -> None:
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.parity = parity
        self.client = None
        self.lock = _PortLock()
        self._unit_ready_at: dict[int, float] = {}
        self._quiet_until = 0.0
        self._quiet_unit = 0
        self._quiet_over = asyncio.Event()

    def is_unit_busy(self, unit_id: int) -> bool:
        """Whether a busy write holds frames to `unit_id` back right now."""
        return self._unit_ready_at.get(int(unit_id), 0.0) > time.monotonic()

    def hold_unit(self, unit_id: int, seconds: float) -> None:
        """Keep frames to `unit_id` back for `seconds`; other units keep the port meanwhile."""
        unit_id = int(unit_id)
        self._unit_ready_at[unit_id] = max(self._unit_ready_at.get(unit_id, 0.0), time.monotonic() + seconds)

    def release_unit(self, unit_id: int) -> None:
        self._unit_ready_at.pop(int(unit_id), None)

    def _hold_off_s(self, unit_id: int) -> float:
        """Seconds until a frame to `unit_id` may go out: its busy window or the port's quiet window."""
        return max(self._unit_ready_at.get(unit_id, 0.0), self._quiet_until) - time.monotonic()

    def _trace_pdu(self, sending: bool, pdu: Any) -> Any:
        """pymodbus hook: the reply a cancelled request left outstanding ends the quiet window."""
        if (
            not sending
            and getattr(pdu, "dev_id", None) == self._quiet_unit
            and self._quiet_until > time.monotonic()
        ):
            self._quiet_until = 0.0
            woken, self._quiet_over = self._quiet_over, asyncio.Event()
            woken.set()
        return pdu

    @contextlib.asynccontextmanager
    async def _port_for_unit(self, unit_id: int):
        """Hold the port lock once `unit_id` is out of its busy window and the port is quiet.

        Waits outside the lock, so other units keep the bus while this one is busy. The
        window is re-checked under the lock: a busy write queued ahead of this caller can
        start it, and a cancelled request ahead of it can leave the port outstanding,
        after the first check.
        """
        unit_id = int(unit_id)
        while True:
            delay = self._hold_off_s(unit_id)
            if delay > 0:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._quiet_over.wait(), delay)
                continue
            await self.lock.acquire(priority=port_priority.get())
            if self._hold_off_s(unit_id) <= 0:
                break
            self.lock.release()
        try:
            yield
        finally:
            self.lock.release()

    @contextlib.asynccontextmanager
    async def baud_session(self, unit_id: int, *, timeout_s: float):
        """Hold the port and talk to `unit_id` at baud rates other than the port's own.

        Every other unit is unreachable until it ends, a motor stop included, so the caller makes
        sure nothing is moving. The port's own baud rate is back before the lock is released,
        whatever ended the session.
        """
        self._require_connected()
        async with self._port_for_unit(unit_id):
            client = self._require_connected()
            previous_retries = client.ctx.retries
            previous_timeout = client.ctx.comm_params.timeout_connect
            client.ctx.retries = 0
            client.ctx.comm_params.timeout_connect = timeout_s
            session = BaudSession(client, int(unit_id))
            try:
                yield session
            finally:
                client.ctx.retries = previous_retries
                client.ctx.comm_params.timeout_connect = previous_timeout
                client.ctx.count_until_disconnect = client.ctx.max_until_disconnect
                try:
                    # A cancelled request may still be answered; let that pass at the old rate.
                    await asyncio.sleep(BAUD_SETTLE_S)
                finally:
                    await self._restore_baudrate(session)

    async def _restore_baudrate(self, session: BaudSession) -> None:
        try:
            session.set_baudrate(self.baudrate)
        except Exception as exc:
            logger.warning("Baud rate restore failed, reopening the port", extra={"port": self.port}, exc_info=exc)
            if await self._reconnect() is False:
                raise ModbusConnectionError(f"Port {self.port} did not return to {self.baudrate} baud") from exc

    def _require_connected(self) -> AsyncModbusSerialClient:
        if self.client is None or self.client.connected is not True:
            raise ModbusConnectionError("Not connected to Modbus device")

        return self.client

    async def _run_with_reconnect_retry(
        self,
        operation: Callable[[AsyncModbusSerialClient], Awaitable[T]],
        *,
        attempts: int,
        failure_message: str,
        unexpected_message: str,
        retry_modbus_errors: bool = False,
        retry_log_context: dict[str, Any] | None = None,
    ) -> T:
        for attempt in range(attempts):
            try:
                client = self._require_connected()
                return await operation(client)

            except TRANSIENT_MODBUS_ERRORS as e:
                cancellation = e.__cause__
                if isinstance(cancellation, asyncio.CancelledError):
                    # pymodbus reports a task cancelled in the middle of a request as an
                    # I/O error. Treating that as transient reconnected the shared bus,
                    # re-sent the request (a write included) and kept the cancelled
                    # caller running for seconds. Hand the cancellation back instead.
                    #
                    # The drive still owes its reply, and RTU frames carry no transaction
                    # id: pymodbus would resolve the next request to that unit with it.
                    # Keep the port quiet until that reply lands (`_trace_pdu`), or the
                    # response timeout passes for a drive that never answers; pymodbus
                    # drops what arrives meanwhile (the cancelled request's future is
                    # done) and clears its receive buffer when the next frame is sent.
                    ctx = self.client.ctx if self.client else None
                    future = getattr(ctx, "response_future", None)
                    if future is None or future.cancelled() or not future.done():
                        timeout = ctx.comm_params.timeout_connect if ctx else self.timeout
                        self._quiet_unit = ctx.request_dev_id if ctx else 0
                        self._quiet_until = max(self._quiet_until, time.monotonic() + timeout)
                    raise cancellation

                if attempt < attempts - 1:
                    reconnected = await self._reconnect()

                    if reconnected is False:
                        raise ModbusConnectionError(f"Reconnection failed after error: {str(e)}") from e

                    continue

                raise ModbusError(f"{failure_message}: {str(e)}") from e

            except ModbusError as e:
                if retry_modbus_errors is True and attempt < attempts - 1:
                    logger.warning(
                        "Modbus operation failed, retrying",
                        extra={
                            **(retry_log_context or {}),
                            "attempt": attempt + 1,
                            "max_attempts": attempts,
                            "error": str(e),
                        },
                    )

                    await asyncio.sleep(0.05 * (attempt + 1))

                    continue

                raise

            except Exception as e:
                raise ModbusError(f"{unexpected_message}: {str(e)}") from e

        raise ModbusError(failure_message)

    def _validate_modbus_response(
        self,
        result: Any,
        *,
        no_response_message: str,
        error_message: str,
    ) -> Any:
        if result is None:
            raise ModbusError(no_response_message)

        if result.isError():
            raise ModbusError(f"{error_message}: {result}")

        return result

    def _validate_registers(
        self,
        result: Any,
        *,
        unit_id: int,
        function_code: int,
        address: int,
        count: int,
    ) -> tuple[int, ...]:
        registers = getattr(result, "registers", None)

        if not isinstance(registers, Sequence):
            raise ModbusError(
                f"Missing register payload from unit {unit_id}, function {function_code}, register {address}"
            )

        if len(registers) != count:
            raise ModbusError(
                f"Expected {count} register(s) from unit {unit_id}, function {function_code}, register "
                f"{address}, got {len(registers)}"
            )

        return tuple(int(value) for value in registers)

    async def _reconnect(self) -> bool:
        try:
            if self.client:
                await self.close()

            await self.connect()

            return self.client is not None and self.client.connected
        except Exception as exc:
            # The caller only reports the original I/O error; without this line nothing
            # says why the port could not be reopened.
            logger.warning("Modbus reconnect failed", extra={"port": self.port}, exc_info=exc)
            return False

    async def connect(self) -> None:
        try:
            self.client = AsyncModbusSerialClient(
                port=self.port,
                baudrate=self.baudrate,
                timeout=self.timeout,
                parity=self.parity,
                bytesize=8,
                retries=3,
                stopbits=1,
                framer=pymodbus.FramerType.RTU,
                trace_pdu=self._trace_pdu,
            )
            
            connected = await self.client.connect()

            if not connected or not self.client.connected:
                raise ModbusConnectionError(
                    f"Failed to connect to Modbus device on port {self.port} "
                    f"(baudrate={self.baudrate}, parity={self.parity})"
                )
                
        except ModbusConnectionError:
            raise
        except ModbusException as e:
            raise ModbusConnectionError(f"Modbus connection error: {str(e)}") from e
        except Exception as e:
            raise ModbusConnectionError(f"Unexpected error during connection: {str(e)}") from e

    async def close(self):
        if self.client is not None:
            self.client.close()

    async def read_register_block(
        self,
        unit_id: int,
        address: int,
        count: int = 1,
        function_code: int = 3,
        attempts: int = 3,
        modbus_retries: Optional[int] = None,
        modbus_timeout_s: Optional[float] = None,
    ) -> tuple[int, ...]:
        """Read registers, retrying inside the port lock.

        `attempts` bounds that retry loop. Callers that are latency bound and have
        their own failure handling pass 1, because a retry here holds the port lock
        for another full device timeout.

        `modbus_retries` and `modbus_timeout_s` override the client's own retry
        count and per-attempt timeout for the duration of this read, so a
        latency-bound read never holds the port lock for the client default
        (3 retries at `timeout`).
        """
        self._require_connected()

        if count <= 0:
            raise ValueError("count must be greater than zero")

        if function_code not in (3, 4):
            raise ValueError("function_code must be 3 or 4")

        attempts = max(1, int(attempts))
        bound = transaction_bound_s.get()
        if bound is not None and modbus_timeout_s is None:
            attempts, modbus_retries, modbus_timeout_s = 1, 0, bound

        async def read_operation(client: AsyncModbusSerialClient) -> tuple[int, ...]:
            if function_code == 4:
                result = await client.read_input_registers(
                    address=address,
                    count=count,
                    device_id=unit_id
                )
            else:
                result = await client.read_holding_registers(
                    address=address,
                    count=count,
                    device_id=unit_id
                )

            result = self._validate_modbus_response(
                result,
                no_response_message=(
                    f"No response from unit {unit_id} while reading function "
                    f"{function_code} "
                    f"{count} register(s) starting at {address}"
                ),
                error_message=f"Read error from unit {unit_id}, function {function_code}, register {address}",
            )

            registers = self._validate_registers(
                result,
                unit_id=unit_id,
                function_code=function_code,
                address=address,
                count=count,
            )

            logger.debug(
                "Modbus register block read",
                extra={
                    "unit_id": unit_id,
                    "function_code": function_code,
                    "address": address,
                    "count": count,
                    "registers": [int(value) for value in registers],
                }
            )

            return registers

        async with self._port_for_unit(unit_id):
            if modbus_retries is None and modbus_timeout_s is None:
                return await self._run_with_reconnect_retry(
                    read_operation,
                    attempts=attempts,
                    failure_message="Modbus read failed after reconnect",
                    unexpected_message=f"Unexpected error reading from unit {unit_id}",
                    retry_modbus_errors=True,
                    retry_log_context={
                        "unit_id": unit_id,
                        "function_code": function_code,
                        "address": address,
                        "count": count,
                    },
                )

            client = self._require_connected()
            previous_retries = client.ctx.retries
            # The transaction reads its response timeout from ctx.comm_params, a copy of
            # client.comm_params: an override written to the client's own object never
            # took effect, and a bounded read still waited the full default timeout.
            previous_timeout = client.ctx.comm_params.timeout_connect
            try:
                if modbus_retries is not None:
                    client.ctx.retries = modbus_retries
                if modbus_timeout_s is not None:
                    client.ctx.comm_params.timeout_connect = modbus_timeout_s
                return await self._run_with_reconnect_retry(
                    read_operation,
                    attempts=attempts,
                    failure_message="Modbus read failed after reconnect",
                    unexpected_message=f"Unexpected error reading from unit {unit_id}",
                    retry_modbus_errors=True,
                    retry_log_context={
                        "unit_id": unit_id,
                        "function_code": function_code,
                        "address": address,
                        "count": count,
                    },
                )
            finally:
                client.ctx.retries = previous_retries
                client.ctx.comm_params.timeout_connect = previous_timeout

    async def read_holding_register_block(
        self,
        unit_id: int,
        address: int,
        count: int = 1,
        attempts: int = 3,
        modbus_retries: Optional[int] = None,
        modbus_timeout_s: Optional[float] = None,
    ) -> tuple[int, ...]:
        return await self.read_register_block(
            unit_id=unit_id,
            address=address,
            count=count,
            function_code=3,
            attempts=attempts,
            modbus_retries=modbus_retries,
            modbus_timeout_s=modbus_timeout_s,
        )

    async def read_input_register_block(
        self,
        unit_id: int,
        address: int,
        count: int = 1,
    ) -> tuple[int, ...]:
        return await self.read_register_block(
            unit_id=unit_id,
            address=address,
            count=count,
            function_code=4,
        )

    async def read_holding_registers(
        self,
        unit_id: int,
        address: int,
        count: int = 1,
    ) -> int:
        registers = await self.read_holding_register_block(
            unit_id=unit_id,
            address=address,
            count=count,
        )

        return int(registers[0])

    async def write_single_register(
        self,
        unit_id: int,
        address: int,
        value: int,
        *,
        busy_after_s: float = 0.0,
    ) -> None:
        """Write one register. `busy_after_s` keeps every later frame to this unit back for
        that long, for writes after which the device stops answering for a while."""
        self._require_connected()

        async def write_operation(client: AsyncModbusSerialClient) -> None:
            result = await client.write_register(
                address=address,
                value=value,
                device_id=int(unit_id)
            )

            self._validate_modbus_response(
                result,
                no_response_message=(
                    f"No response from unit {unit_id} while writing "
                    f"value {value} to register {address}"
                ),
                error_message=f"Write error to unit {unit_id}, register {address}",
            )

        bound = transaction_bound_s.get()

        async with self._port_for_unit(unit_id):
            if bound is None:
                await self._run_with_reconnect_retry(
                    write_operation,
                    attempts=2,
                    failure_message="Modbus write failed after reconnect",
                    unexpected_message=f"Unexpected error writing to unit {unit_id}",
                )
            else:
                client = self._require_connected()
                previous_retries = client.ctx.retries
                previous_timeout = client.ctx.comm_params.timeout_connect
                try:
                    client.ctx.retries = 0
                    client.ctx.comm_params.timeout_connect = bound
                    await self._run_with_reconnect_retry(
                        write_operation,
                        attempts=1,
                        failure_message="Modbus write failed after reconnect",
                        unexpected_message=f"Unexpected error writing to unit {unit_id}",
                    )
                finally:
                    client.ctx.retries = previous_retries
                    client.ctx.comm_params.timeout_connect = previous_timeout
            if busy_after_s > 0:
                self.hold_unit(unit_id, busy_after_s)

"""Remote stop: a software stop for a supervisor away from the machine.

It stops all motion through the worker's e-stop path (interlock block, running command cancelled,
queue discarded, needs-home), never through the command queue. It is not an emergency stop and
does not replace the physical e-stop or a person at the machine.

The WebSocket session keeps a pre-opened channel for the press. In supervised mode it is also a
dead-man: missed heartbeats or a dropped socket stop the robot. Outside a supervised session a
dropped socket changes nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from fastapi import WebSocket

from openshelf_os.operating_mode import OperatingMode
from openshelf_os.robot.worker import REMOTE_STOP_CODE, REMOTE_STOP_MESSAGE
from openshelf_os_server.core.robot import get_robot_instance, get_robot_worker
from openshelf_os_server.settings import get_operating_mode, get_settings

logger = logging.getLogger(__name__)

WS_ENDPOINT = "/api/robot/remote-stop/ws"
DEADMAN_DEFAULT_MS = 1500
DEADMAN_MIN_MS = 300
DEADMAN_MAX_MS = 10000
WATCHDOG_TICK_S = 0.05
# uvicorn closes every socket with 1012 when the service shuts down or reloads; the worker's own
# shutdown handles motion then, and a dead-man trip would record the running command as failed.
SERVICE_RESTART_CLOSE_CODE = 1012

_background_tasks: set[asyncio.Task[Any]] = set()


class RemoteStopUnavailable(Exception):
	def __init__(self, code: str) -> None:
		super().__init__(code)
		self.code = code


def _spawn(coro: Any) -> asyncio.Task[Any]:
	task = asyncio.create_task(coro)
	_background_tasks.add(task)
	task.add_done_callback(_background_tasks.discard)
	return task


async def trigger_remote_stop(reason: str, *, source: str) -> dict[str, Any]:
	"""Stop all motion now. Raises RemoteStopUnavailable when there is no robot to stop.

	Shielded: a caller cancelled mid-stop (a socket closing, a client hanging up) must not cut
	the e-stop path between the interlock block and the cleanup that cancels the command."""
	return await asyncio.shield(_spawn(_apply_remote_stop(reason, source)))


async def _apply_remote_stop(reason: str, source: str) -> dict[str, Any]:
	received = time.monotonic()
	logger.info(
		"Remote stop received",
		extra={"source": source, "reason": reason, "wall_time": time.time()},
	)
	if get_operating_mode() == OperatingMode.mock:
		from openshelf_os_server.core.mock_robot import get_mock_robot_runtime  # noqa: PLC0415

		await get_mock_robot_runtime().remote_stop()
		return {"code": REMOTE_STOP_CODE, "message": REMOTE_STOP_MESSAGE, "already_stopped": False, "mode": "mock"}

	if get_settings().robot.enabled is False:
		raise RemoteStopUnavailable("robot_disabled")
	try:
		worker = await get_robot_worker()
	except ValueError:
		robot = get_robot_instance()
		if robot is None:
			raise RemoteStopUnavailable("robot_not_initialized") from None
		# Startup homing runs in configure, before the worker exists. Blocking parks it; nothing
		# releases the interlock until the API restarts, which is the reset here.
		robot.block_motion_for_safety()
		try:
			await robot.stop_motion()
		except Exception as exc:
			logger.warning("Remote stop could not send stop frames during startup", exc_info=exc)
		logger.warning("Remote stop during startup: motion parked until the API restarts", extra={"source": source})
		return {
			"code": REMOTE_STOP_CODE,
			"message": REMOTE_STOP_MESSAGE,
			"already_stopped": False,
			"mode": get_operating_mode().value,
			"robot_starting": True,
		}

	already_stopped = await worker.remote_stop(reason)
	elapsed_ms = (time.monotonic() - received) * 1000
	safety = getattr(getattr(worker, "_robot", None), "_motion_safety", None)
	blocked_for = safety.blocked_for_s() if safety is not None and hasattr(safety, "blocked_for_s") else None
	logger.info(
		"Remote stop applied",
		extra={
			"source": source,
			"already_stopped": already_stopped,
			# Receipt to interlock block; stale when the interlock was already blocked.
			"block_ms": None if blocked_for is None else round(max(elapsed_ms - blocked_for * 1000, 0.0), 1),
			"applied_ms": round(elapsed_ms, 1),
		},
	)

	from openshelf_os_server.core.cycle_test import get_cycle_test_manager  # noqa: PLC0415

	get_cycle_test_manager().abort()
	return {
		"code": REMOTE_STOP_CODE,
		"message": REMOTE_STOP_MESSAGE,
		"already_stopped": already_stopped,
		"mode": get_operating_mode().value,
	}


async def current_stop_state() -> dict[str, Any]:
	"""Whether the robot is stopped now, so a client reconnecting after a dropped socket learns
	that its own dead-man (or anyone's stop) fired while it was away."""
	if get_operating_mode() == OperatingMode.mock:
		return {"stopped": False, "stop_code": None}
	try:
		worker = await get_robot_worker()
	except ValueError:
		return {"stopped": False, "stop_code": None}
	is_stopped = getattr(worker, "_is_emergency_stopped", False) is True
	return {"stopped": is_stopped, "stop_code": getattr(worker, "_emergency_stop_code", None) if is_stopped else None}


def clamp_deadman_ms(value: Any) -> int:
	try:
		ms = int(value)
	except (TypeError, ValueError):
		return DEADMAN_DEFAULT_MS
	return max(DEADMAN_MIN_MS, min(DEADMAN_MAX_MS, ms))


class RemoteStopSession:
	"""One remote stop WebSocket. Client messages (JSON text):
	{"type": "stop"}; {"type": "heartbeat", "seq": n}; {"type": "supervise", "deadman_ms": n};
	{"type": "release"}. Supervision arms the dead-man; release disarms it before a clean close."""

	def __init__(self, websocket: WebSocket, user: Any) -> None:
		self.websocket = websocket
		self.user = user
		self.label = getattr(user, "email", None) or f"user {getattr(user, 'id', '?')}"
		self.supervised = False
		self.window_s = DEADMAN_DEFAULT_MS / 1000
		self.last_beat = time.monotonic()
		self._send_lock = asyncio.Lock()

	async def _send(self, payload: dict[str, Any]) -> None:
		try:
			async with self._send_lock:
				await self.websocket.send_text(json.dumps(payload))
		except Exception as exc:
			# The socket may already be gone; the receive loop sees the disconnect.
			logger.debug("Remote stop socket send failed", exc_info=exc)

	def _audit(self, request_body: dict[str, Any], status: int, response_body: dict[str, Any]) -> None:
		from openshelf_os_server.middleware.audit import write_audit_entry  # noqa: PLC0415

		client = self.websocket.client
		_spawn(
			write_audit_entry(
				method="WS",
				endpoint=WS_ENDPOINT,
				request_body=request_body,
				response_status=status,
				response_body=response_body,
				ip_address=client.host if client else "",
				user_agent=self.websocket.headers.get("user-agent") or "",
				user_id=getattr(self.user, "id", None),
			)
		)

	async def _stop(self, reason: str, source: str, request_body: dict[str, Any]) -> None:
		received_wall = time.time()
		started = time.monotonic()
		try:
			result = await trigger_remote_stop(reason, source=source)
		except RemoteStopUnavailable as exc:
			from openshelf_os_server.errors import CODE_MESSAGES  # noqa: PLC0415

			body = {"code": exc.code, "message": CODE_MESSAGES.get(exc.code, "")}
			await self._send({"type": "error", **body})
			self._audit(request_body, 503, body)
			return
		except Exception as exc:
			logger.error("Remote stop failed", exc_info=exc)
			body = {"code": "internal_error", "message": ""}
			await self._send({"type": "error", **body})
			self._audit(request_body, 500, body)
			return
		await self._send(
			{
				"type": "stopped",
				"source": source,
				**result,
				"received_wall_time": received_wall,
				"server_ms": round((time.monotonic() - started) * 1000, 1),
			}
		)
		self._audit(request_body, 200, result)

	async def _trip(self, cause: str) -> None:
		self.supervised = False
		reason = (
			f"Remote stop: supervisor heartbeat lost ({self.label})"
			if cause == "heartbeat_lost"
			else f"Remote stop: supervisor connection lost ({self.label})"
		)
		logger.warning("Remote stop dead-man tripped", extra={"cause": cause, "user": self.label})
		# Shielded with its reply and audit row: the session may close while it runs.
		await asyncio.shield(_spawn(self._stop(reason, f"deadman:{cause}", {"type": "deadman", "cause": cause})))

	async def _watch(self) -> None:
		while True:
			await asyncio.sleep(WATCHDOG_TICK_S)
			if self.supervised is True and time.monotonic() - self.last_beat > self.window_s:
				await self._trip("heartbeat_lost")

	async def run(self) -> None:
		await self._send({"type": "ready", "supervised": False, "deadman_ms": DEADMAN_DEFAULT_MS, **await current_stop_state()})
		watchdog = asyncio.create_task(self._watch())
		try:
			while True:
				message = await self.websocket.receive()
				if message["type"] == "websocket.disconnect":
					code = message.get("code", 1000)
					if self.supervised is True:
						if code == SERVICE_RESTART_CLOSE_CODE:
							logger.info("Remote stop session closed by the service restart; no dead-man trip")
						else:
							watchdog.cancel()
							await self._trip("disconnected")
					return
				await self._handle(message.get("text"))
		finally:
			watchdog.cancel()

	async def _handle(self, text: Optional[str]) -> None:
		try:
			data = json.loads(text or "")
		except ValueError:
			data = None
		kind = data.get("type") if isinstance(data, dict) else None
		if kind == "stop":
			await asyncio.shield(_spawn(self._stop(f"Remote stop pressed ({self.label})", "ws", {"type": "stop"})))
		elif kind == "heartbeat":
			self.last_beat = time.monotonic()
			await self._send({"type": "heartbeat", "seq": data.get("seq"), "server_time": time.time()})
		elif kind == "supervise":
			ms = clamp_deadman_ms(data.get("deadman_ms", DEADMAN_DEFAULT_MS))
			self.window_s = ms / 1000
			self.last_beat = time.monotonic()
			self.supervised = True
			logger.info("Remote stop supervision armed", extra={"user": self.label, "deadman_ms": ms})
			await self._send({"type": "supervising", "deadman_ms": ms})
			self._audit({"type": "supervise", "deadman_ms": ms}, 200, {"supervised": True})
		elif kind == "release":
			was_supervised = self.supervised
			self.supervised = False
			await self._send({"type": "released"})
			if was_supervised is True:
				logger.info("Remote stop supervision released", extra={"user": self.label})
				self._audit({"type": "release"}, 200, {"supervised": False})
		else:
			await self._send({"type": "error", "code": "bad_request", "message": ""})

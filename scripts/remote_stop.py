#!/usr/bin/env python3
"""Remote stop client for scripts that move a robot from a laptop. Stdlib only.

A software stop for a supervisor away from the machine. It is not an emergency stop and never
replaces the physical e-stop or a person at the machine.

It keeps the device's remote stop WebSocket (/api/robot/remote-stop/ws) open before any motion,
reads the terminal in cbreak mode on a thread, and sends the stop the moment Space or Esc is
pressed (HTTP POST /api/robot/remote-stop when the socket is down). Ctrl-C keeps its meaning:
cbreak leaves SIGINT to the calling script. Armed (supervised), it heartbeats every quarter of the
dead-man window, so a dropped connection or a hung script stops the robot on the server side.
After any stop, `check()` raises RemoteStopped and the calling script must not move the robot.

As a module:

    with RemoteStop("http://127.0.0.1:18000", token=None) as guard:
        guard.arm()            # supervised from here on
        ...                    # call guard.check() between steps
        guard.release()        # before a clean exit; closing also releases

As a stop pad (no motion of its own):

    scripts/remote_stop.py --api-url http://127.0.0.1:18000 [--supervise] [--deadman-ms 1500]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

WS_PATH = "/api/robot/remote-stop/ws"
HTTP_PATH = "/api/robot/remote-stop"
DEADMAN_DEFAULT_MS = 1500
STOP_KEYS = {b" ": "space", b"\x1b": "esc"}
CONNECT_TIMEOUT_S = 5.0
HTTP_TIMEOUT_S = 5.0
# No answer on the socket within this: send the stop over HTTP as well (a half-open socket
# accepts the frame and never answers).
ACK_TIMEOUT_S = 0.3
RECONNECT_MAX_S = 2.0


class RemoteStopped(BaseException):
	"""The robot was remote-stopped; the script must not move it again. A BaseException, like
	KeyboardInterrupt, so it unwinds past a script's `except Exception` step handlers."""


class _Socket:
	"""Just enough RFC 6455 for one client: masked text frames out, pings answered."""

	def __init__(self, url: str, token: Optional[str]) -> None:
		parsed = urllib.parse.urlsplit(url)
		secure = parsed.scheme in ("https", "wss")
		host = parsed.hostname or "127.0.0.1"
		port = parsed.port or (443 if secure else 80)
		raw = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
		raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
		self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if secure else raw
		key = base64.b64encode(os.urandom(16)).decode()
		path = (parsed.path.rstrip("/") + WS_PATH) if parsed.path not in ("", "/") else WS_PATH
		lines = [
			f"GET {path} HTTP/1.1",
			f"Host: {host}:{port}",
			"Upgrade: websocket",
			"Connection: Upgrade",
			f"Sec-WebSocket-Key: {key}",
			"Sec-WebSocket-Version: 13",
			"User-Agent: opshelf-remote-stop-script",
		]
		if token:
			lines.append(f"Authorization: Bearer {token}")
		self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
		head = b""
		while b"\r\n\r\n" not in head:
			chunk = self.sock.recv(4096)
			if not chunk:
				raise ConnectionError("remote stop socket closed during the handshake")
			head += chunk
		status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
		if " 101 " not in status_line + " ":
			raise ConnectionError(f"remote stop socket refused: {status_line}")
		self._buffer = head.split(b"\r\n\r\n", 1)[1]
		self.sock.settimeout(None)
		self._send_lock = threading.Lock()

	def _frame(self, opcode: int, payload: bytes) -> bytes:
		header = bytes([0x80 | opcode])
		length = len(payload)
		if length < 126:
			header += bytes([0x80 | length])
		elif length < 65536:
			header += bytes([0x80 | 126]) + struct.pack("!H", length)
		else:
			header += bytes([0x80 | 127]) + struct.pack("!Q", length)
		mask = os.urandom(4)
		return header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

	def send(self, payload: dict[str, Any]) -> None:
		self._send_raw(0x1, json.dumps(payload).encode())

	def _send_raw(self, opcode: int, payload: bytes) -> None:
		with self._send_lock:
			self.sock.sendall(self._frame(opcode, payload))

	def _read(self, n: int) -> bytes:
		while len(self._buffer) < n:
			chunk = self.sock.recv(65536)
			if not chunk:
				raise ConnectionError("remote stop socket closed")
			self._buffer += chunk
		data, self._buffer = self._buffer[:n], self._buffer[n:]
		return data

	def receive(self) -> Optional[dict[str, Any]]:
		"""The next JSON message; answers pings itself. Raises ConnectionError on close."""
		while True:
			first, second = self._read(2)
			opcode = first & 0x0F
			length = second & 0x7F
			if length == 126:
				length = struct.unpack("!H", self._read(2))[0]
			elif length == 127:
				length = struct.unpack("!Q", self._read(8))[0]
			payload = self._read(length)
			if opcode == 0x9:
				self._send_raw(0xA, payload)
			elif opcode == 0x8:
				code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
				raise ConnectionError(f"remote stop socket closed by the server ({code})")
			elif opcode == 0x1:
				try:
					return json.loads(payload.decode())
				except ValueError:
					return None

	def close(self) -> None:
		try:
			self._send_raw(0x8, struct.pack("!H", 1000))
		except OSError:
			pass
		try:
			self.sock.close()
		except OSError:
			pass


class RemoteStop:
	def __init__(
		self,
		api_url: str,
		token: Optional[str] = None,
		*,
		deadman_ms: int = DEADMAN_DEFAULT_MS,
		keyboard: bool = True,
		log: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True),
	) -> None:
		self.api_url = api_url.rstrip("/")
		self.token = token
		self.deadman_ms = deadman_ms
		self.keyboard = keyboard
		self.log = log
		self.stopped = threading.Event()
		self.stop_reason: Optional[str] = None
		self.supervised = False
		# Time without an open socket while armed: the dead-man could not cover it.
		self.unsupervised_gaps: list[float] = []
		self._socket: Optional[_Socket] = None
		self._connected = threading.Event()
		self._closing = threading.Event()
		self._pending_stop_at: Optional[float] = None
		self._wake = threading.Event()
		self._threads: list[threading.Thread] = []
		self._tty_state: Any = None

	# -- lifecycle ------------------------------------------------------------------

	def __enter__(self) -> "RemoteStop":
		self.start()
		return self

	def __exit__(self, *_exc: Any) -> None:
		self.close()

	def start(self, wait_s: float = CONNECT_TIMEOUT_S) -> None:
		"""Open the socket (and the keyboard) before any motion. Raises if it cannot connect."""
		self._spawn(self._socket_loop, "remote-stop-socket")
		if not self._connected.wait(wait_s):
			self.close()
			raise ConnectionError(f"remote stop socket did not open at {self.api_url}{WS_PATH}")
		self._spawn(self._heartbeat_loop, "remote-stop-heartbeat")
		if self.keyboard:
			self._start_keyboard()

	def arm(self) -> None:
		"""Supervised mode: missed heartbeats or a dropped socket stop the robot."""
		self.supervised = True
		self._send({"type": "supervise", "deadman_ms": self.deadman_ms})
		self._wake.set()
		self.log(f"remote stop armed: Space or Esc stops the robot; dead-man {self.deadman_ms} ms")

	def release(self) -> None:
		"""Leave supervised mode before a clean exit, so closing does not stop the robot."""
		if self.supervised:
			self.supervised = False
			self._send({"type": "release"})

	def close(self) -> None:
		self.release()
		self._closing.set()
		self._wake.set()
		sock = self._socket
		if sock is not None:
			time.sleep(0.05)  # let the release frame go out before the close
			sock.close()
		self._restore_tty()

	def check(self) -> None:
		if self.stopped.is_set():
			raise RemoteStopped(self.stop_reason or "remote stop")

	# -- stop -----------------------------------------------------------------------

	def stop(self, why: str = "requested") -> None:
		"""Send the remote stop now: over the open socket, else over HTTP."""
		self.stop_reason = f"remote stop ({why})"
		self.stopped.set()
		sent_at = time.monotonic()
		self._pending_stop_at = sent_at
		if self._send({"type": "stop"}):
			self.log(f"\nREMOTE STOP sent ({why})")

			def fallback() -> None:
				time.sleep(ACK_TIMEOUT_S)
				if self._pending_stop_at == sent_at:
					self.log("REMOTE STOP: no answer on the socket, sending over HTTP")
					self._http_stop()

			self._spawn(fallback, "remote-stop-fallback")
			return
		self.log(f"\nREMOTE STOP ({why}): socket down, sending over HTTP")
		self._http_stop()

	def _http_stop(self) -> None:
		request = urllib.request.Request(self.api_url + HTTP_PATH, data=b"", method="POST")
		if self.token:
			request.add_header("Authorization", f"Bearer {self.token}")
		started = time.monotonic()
		try:
			with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
				body = json.loads(response.read() or b"{}")
			self.log(f"REMOTE STOP confirmed over HTTP in {(time.monotonic() - started) * 1000:.0f} ms: {body.get('message')}")
		except (urllib.error.URLError, OSError, ValueError) as exc:
			self.log(f"REMOTE STOP NOT CONFIRMED: {exc}. Use the emergency stop at the machine.")

	# -- socket ---------------------------------------------------------------------

	def _spawn(self, target: Callable[[], None], name: str) -> None:
		thread = threading.Thread(target=target, name=name, daemon=True)
		thread.start()
		self._threads.append(thread)

	def _send(self, payload: dict[str, Any]) -> bool:
		sock = self._socket
		if sock is None:
			return False
		try:
			sock.send(payload)
			return True
		except OSError:
			return False

	def _socket_loop(self) -> None:
		backoff = 0.2
		lost_at: Optional[float] = None
		while not self._closing.is_set():
			try:
				sock = _Socket(self.api_url, self.token)
			except OSError as exc:
				if lost_at is None and self.supervised:
					lost_at = time.monotonic()
				self.log(f"remote stop socket: {exc}; retrying")
				time.sleep(backoff)
				backoff = min(backoff * 2, RECONNECT_MAX_S)
				continue
			backoff = 0.2
			self._socket = sock
			if self.supervised:
				self._send({"type": "supervise", "deadman_ms": self.deadman_ms})
			if lost_at is not None:
				gap = time.monotonic() - lost_at
				self.unsupervised_gaps.append(gap)
				self.log(f"remote stop socket back after {gap:.1f} s unsupervised")
				lost_at = None
			self._connected.set()
			try:
				while True:
					message = sock.receive()
					if message is not None:
						self._on_message(message)
			except (OSError, ConnectionError) as exc:
				self._socket = None
				if self._closing.is_set():
					return
				if self.supervised:
					lost_at = time.monotonic()
				self.log(f"remote stop socket lost: {exc}; reconnecting")

	def _on_message(self, message: dict[str, Any]) -> None:
		kind = message.get("type")
		if kind == "ready" and self.supervised and message.get("stopped") is True and not self.stopped.is_set():
			# Reconnected while armed into a stopped robot: the dead-man fired on the dropped
			# socket (or someone else stopped it) while the trip reply could not reach us.
			self.stop_reason = f"remote stop (robot found stopped on reconnect: {message.get('stop_code')})"
			self.stopped.set()
			self.log(f"\nREMOTE STOP: the robot was stopped while the socket was down ({message.get('stop_code')})")
		elif kind == "stopped":
			source = message.get("source")
			if source != "ws" or not self.stopped.is_set():
				# A dead-man trip, or a stop from another client on this session.
				self.stop_reason = f"remote stop ({source})"
				self.stopped.set()
			if self._pending_stop_at is not None:
				rtt = (time.monotonic() - self._pending_stop_at) * 1000
				self._pending_stop_at = None
				self.log(f"REMOTE STOP confirmed: round trip {rtt:.0f} ms, server {message.get('server_ms')} ms")
			else:
				self.log(f"\nREMOTE STOP by the server ({source}): {message.get('message')}")
		elif kind == "error":
			self.log(f"remote stop error: {message.get('code')}")
			if self._pending_stop_at is not None:
				self._pending_stop_at = None
				self._http_stop()

	def _heartbeat_loop(self) -> None:
		seq = 0
		while not self._closing.is_set():
			# Unarmed, a slow keepalive for the proxies; armed, four beats per dead-man window.
			interval = max(self.deadman_ms / 4000, 0.05) if self.supervised else 10.0
			self._wake.wait(interval)
			self._wake.clear()
			seq += 1
			self._send({"type": "heartbeat", "seq": seq})

	# -- keyboard -------------------------------------------------------------------

	def _start_keyboard(self) -> None:
		if not sys.stdin.isatty():
			self.log("remote stop: stdin is not a terminal; no stop key (the dead-man still applies)")
			return
		import termios  # noqa: PLC0415
		import tty  # noqa: PLC0415

		fd = sys.stdin.fileno()
		self._tty_state = termios.tcgetattr(fd)
		tty.setcbreak(fd)
		self._spawn(lambda: self._keyboard_loop(fd), "remote-stop-keyboard")

	def _keyboard_loop(self, fd: int) -> None:
		while not self._closing.is_set():
			ready, _, _ = select.select([fd], [], [], 0.1)
			if not ready:
				continue
			try:
				key = os.read(fd, 1)
			except OSError:
				return
			if key in STOP_KEYS:
				self.stop(STOP_KEYS[key])

	def _restore_tty(self) -> None:
		if self._tty_state is None:
			return
		import termios  # noqa: PLC0415

		try:
			termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._tty_state)
		except (OSError, termios.error):
			pass
		self._tty_state = None


def main(argv: Optional[list[str]] = None) -> int:
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--api-url", required=True, help="Device API base, e.g. http://127.0.0.1:18000 (a remote -f forward)")
	parser.add_argument("--token", default=os.environ.get("OPSHELF_TOKEN"), help="Bearer token (env OPSHELF_TOKEN); development mode needs none")
	parser.add_argument("--supervise", action="store_true", help="Arm the dead-man: losing this pad stops the robot")
	parser.add_argument("--deadman-ms", type=int, default=DEADMAN_DEFAULT_MS)
	parser.add_argument("--stop-now", action="store_true", help="Send one remote stop and exit")
	args = parser.parse_args(argv)

	guard = RemoteStop(args.api_url, args.token, deadman_ms=args.deadman_ms, keyboard=not args.stop_now)
	try:
		guard.start()
	except OSError as exc:
		print(f"error: {exc}", file=sys.stderr)
		return 2
	try:
		if args.stop_now:
			guard.stop("--stop-now")
			deadline = time.monotonic() + 2.0
			while guard._pending_stop_at is not None and time.monotonic() < deadline:
				time.sleep(0.01)
			return 0
		if args.supervise:
			guard.arm()
		print("Remote stop pad: Space or Esc stops the robot; Ctrl-C exits (releasing supervision first).", file=sys.stderr)
		while True:
			time.sleep(0.5)
	except KeyboardInterrupt:
		return 0
	finally:
		guard.close()


if __name__ == "__main__":
	sys.exit(main())

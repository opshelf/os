from __future__ import annotations
from openshelf_os_server.documentation import response_docs

import asyncio
import fcntl
import os
import socket
import struct
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from openshelf_os_server.core.logging_config import get_logger
from openshelf_os_server.errors import api_error, render_sentence
from openshelf_os_server.routers.auth_deps import get_current_user, require_permissions

logger = get_logger(__name__)

router = APIRouter(tags=["wifi"])

WIFI_INTERFACE = "wlan0"
CONNECTION_NAME = "opshelf-wifi"
PENDING_NAME = "opshelf-wifi-pending"
CONFIG_FILE = Path("/boot/firmware/wifi.cfg")
ROUTE_TABLE = Path("/proc/net/route")
# NetworkManager adds this to the default-route metric of a link that fails its connectivity
# check, so a route at or above it does not reach the internet.
NO_INTERNET_METRIC = 20000
RADIO_READY_SECONDS = 10.0
DBUS_ADDRESS = "unix:path=/run/dbus/system_bus_socket"
NMCLI_WAIT_SECONDS = "30"
SUBPROCESS_TIMEOUT_SECONDS = 45.0


class WifiStatus(BaseModel):
	connected: bool
	ssid: str | None = None
	signal: int | None = None
	ip: str | None = None
	# Whether the radio is switched on (not rfkill-blocked).
	radio_enabled: bool = False
	# Whether a network was chosen for this machine (provisioning or a connect) and the radio
	# is meant to be on: onboarding preselects Wi-Fi only then.
	configured: bool = False
	# Wi-Fi is allowed (wifi.cfg) but the radio is off: the device's network-role service keeps
	# it on standby while a wired uplink has internet, and switches it back on when that ends.
	standby: bool = False


class WifiRadioRequest(BaseModel):
	enabled: bool
	# Turning the radio off on a machine whose only internet is Wi-Fi takes it off the fleet
	# relay. Only someone standing at the machine may choose that.
	allow_offline: bool = False


class WifiNetwork(BaseModel):
	ssid: str
	signal: int
	security: str
	in_use: bool


class WifiNetworkList(BaseModel):
	networks: list[WifiNetwork]


class WifiConnectRequest(BaseModel):
	ssid: str
	password: str


class WifiConnectResponse(BaseModel):
	success: bool
	ssid: str
	message: str
	code: str = "wifi_connected"
	params: dict[str, str] = {}


class _NmcliResult:
	def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
		self.returncode = returncode
		self.stdout = stdout
		self.stderr = stderr

	@property
	def ok(self) -> bool:
		return self.returncode == 0


async def _run_nmcli(*args: str) -> _NmcliResult:
	env = {**os.environ, "DBUS_SYSTEM_BUS_ADDRESS": DBUS_ADDRESS}
	try:
		process = await asyncio.create_subprocess_exec(
			"nmcli",
			*args,
			stdout=asyncio.subprocess.PIPE,
			stderr=asyncio.subprocess.PIPE,
			env=env,
		)
	except FileNotFoundError as exc:
		logger.error("wifi_nmcli_missing", error=str(exc), exc_info=exc)
		raise api_error(
			status.HTTP_500_INTERNAL_SERVER_ERROR,
			"wifi_unavailable",
			"",
		) from exc

	try:
		stdout_bytes, stderr_bytes = await asyncio.wait_for(
			process.communicate(), timeout=SUBPROCESS_TIMEOUT_SECONDS
		)
	except asyncio.TimeoutError:
		process.kill()
		await process.wait()
		return _NmcliResult(124, "", "nmcli timed out")

	return _NmcliResult(
		process.returncode if process.returncode is not None else 1,
		stdout_bytes.decode(errors="replace"),
		stderr_bytes.decode(errors="replace"),
	)


def _split_terse_line(line: str) -> list[str]:
	fields: list[str] = []
	current: list[str] = []
	index = 0
	while index < len(line):
		char = line[index]
		if char == "\\" and index + 1 < len(line):
			current.append(line[index + 1])
			index += 2
			continue
		if char == ":":
			fields.append("".join(current))
			current = []
			index += 1
			continue
		current.append(char)
		index += 1
	fields.append("".join(current))
	return fields


def _wlan_ip() -> str | None:
	try:
		sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
		ip = socket.inet_ntoa(
			fcntl.ioctl(
				sock.fileno(),
				0x8915,
				struct.pack("256s", WIFI_INTERFACE.encode()),
			)[20:24]
		)
		sock.close()
		return ip
	except OSError:
		return None


def _read_config(strict: bool = False) -> dict[str, str]:
	"""Parse wifi.cfg. A missing file is empty; other read errors are swallowed unless strict."""
	try:
		text = CONFIG_FILE.read_text(encoding="utf-8")
	except FileNotFoundError:
		return {}
	except OSError:
		if strict:
			raise
		return {}
	values: dict[str, str] = {}
	for line in text.splitlines():
		key, sep, value = line.partition("=")
		if sep != "":
			values[key.strip()] = value.strip()
	return values


def _is_allowed(config: dict[str, str]) -> bool:
	return CONFIG_FILE.exists() and config.get("radio", "on") != "off"


def _is_configured(config: dict[str, str]) -> bool:
	return config.get("ssid", "") != "" and config.get("radio", "on") != "off"


async def _radio_enabled() -> bool | None:
	"""True or False as nmcli reports it; None when the query failed (never read as off)."""
	result = await _run_nmcli("radio", "wifi")
	if not result.ok:
		return None
	state = result.stdout.strip()
	if state in ("enabled", "disabled"):
		return state == "enabled"
	return None


async def active_status() -> WifiStatus:
	radio_state = await _radio_enabled()
	radio_enabled = radio_state is True
	config = _read_config()
	configured = _is_configured(config)
	standby = radio_state is False and _is_allowed(config)
	result = await _run_nmcli("-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi")
	if result.ok:
		for line in result.stdout.splitlines():
			fields = _split_terse_line(line)
			if len(fields) >= 2 and fields[0] == "yes":
				signal = int(fields[2]) if len(fields) >= 3 and fields[2].isdigit() else None
				return WifiStatus(
					connected=True,
					ssid=fields[1] or None,
					signal=signal,
					ip=_wlan_ip(),
					radio_enabled=radio_enabled,
					configured=configured,
					standby=standby,
				)
	return WifiStatus(
		connected=False,
		ssid=None,
		signal=None,
		ip=_wlan_ip(),
		radio_enabled=radio_enabled,
		configured=configured,
		standby=standby,
	)


async def _active_connection_name() -> str | None:
	result = await _run_nmcli("-t", "-f", "NAME,DEVICE", "connection", "show", "--active")
	if not result.ok:
		return None
	for line in result.stdout.splitlines():
		fields = _split_terse_line(line)
		if len(fields) >= 2 and fields[1] == WIFI_INTERFACE:
			return fields[0]
	return None


def _write_config(**updates: str) -> None:
	"""Merge keys into wifi.cfg atomically, keeping the ones not given (prefer_5ghz, credentials).

	Raises OSError when the file cannot be read or written: the boot helper re-applies it on
	every boot, so a caller must not report success for a change that was not persisted.
	"""
	config = _read_config(strict=True)
	config.update(updates)
	order = ["radio", "ssid", "password"]
	keys = [key for key in order if key in config] + [key for key in config if key not in order]
	_replace_config("".join(f"{key}={config[key]}\n" for key in keys))


def _replace_config(text: str) -> None:
	CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
	temp_path = CONFIG_FILE.with_name(f".{CONFIG_FILE.name}.{uuid.uuid4().hex}.tmp")
	try:
		fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
		with os.fdopen(fd, "w", encoding="utf-8") as handle:
			handle.write(text)
			handle.flush()
			os.fsync(handle.fileno())
		os.replace(temp_path, CONFIG_FILE)
	finally:
		temp_path.unlink(missing_ok=True)
	try:
		os.chmod(CONFIG_FILE, 0o600)
	except OSError:
		# The boot partition is FAT: modes are fixed by the mount and may refuse chmod.
		pass


def _default_route_interfaces() -> dict[str, int]:
	"""{interface: lowest default-route metric} from the kernel's IPv4 routing table."""
	routes: dict[str, int] = {}
	try:
		lines = ROUTE_TABLE.read_text().splitlines()[1:]
	except OSError:
		return routes
	for line in lines:
		# Iface Destination Gateway Flags RefCnt Use Metric Mask ...
		fields = line.split()
		if len(fields) < 8 or fields[1] != "00000000" or fields[7] != "00000000":
			continue
		metric = int(fields[6]) if fields[6].isdigit() else 0
		routes[fields[0]] = min(metric, routes.get(fields[0], metric))
	return routes


def wifi_is_only_uplink() -> bool:
	"""True when Wi-Fi carries the default route and no other link reaches the internet."""
	routes = _default_route_interfaces()
	if WIFI_INTERFACE not in routes:
		return False
	return not any(
		metric < NO_INTERNET_METRIC for iface, metric in routes.items() if iface != WIFI_INTERFACE
	)


async def _wait_for_radio_ready() -> None:
	"""Wait until wlan0 leaves "unavailable" after an unblock, so a scan right away finds networks."""
	loop = asyncio.get_running_loop()
	deadline = loop.time() + RADIO_READY_SECONDS
	while loop.time() < deadline:
		result = await _run_nmcli("-t", "-f", "DEVICE,STATE", "device")
		for line in result.stdout.splitlines():
			fields = _split_terse_line(line)
			if len(fields) >= 2 and fields[0] == WIFI_INTERFACE and fields[1] != "unavailable":
				return
		await asyncio.sleep(0.5)


async def _enable_radio() -> None:
	# Radio first: opshelf-netroles ignores a radio while wifi.cfg does not allow Wi-Fi.
	was_enabled = await _radio_enabled()
	result = await _run_nmcli("radio", "wifi", "on")
	if not result.ok:
		logger.error("wifi_radio_switch_failed", enabled=True, error=result.stderr.strip())
		raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "wifi_radio_failed", "")
	try:
		_write_config(radio="on")
	except OSError as exc:
		logger.error("wifi_config_write_failed", enabled=True, exc_info=exc)
		# Keep the radio and wifi.cfg in agreement: the boot helper re-applies the file.
		# An unknown prior state is left alone rather than guessed.
		if was_enabled is False:
			await _run_nmcli("radio", "wifi", "off")
		raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "wifi_radio_failed", "") from exc


async def _disable_radio() -> None:
	# wifi.cfg first: while it allows Wi-Fi, opshelf-netroles treats an off radio as a boot wait
	# and may switch it back on between the two steps.
	try:
		previous = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else None
		_write_config(radio="off")
	except OSError as exc:
		logger.error("wifi_config_write_failed", enabled=False, exc_info=exc)
		raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "wifi_radio_failed", "") from exc
	try:
		result = await _run_nmcli("radio", "wifi", "off")
	except BaseException:
		_restore_config(previous)
		raise
	if not result.ok:
		logger.error("wifi_radio_switch_failed", enabled=False, error=result.stderr.strip())
		_restore_config(previous)
		raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "wifi_radio_failed", "")


def _restore_config(previous: str | None) -> None:
	try:
		if previous is None:
			CONFIG_FILE.unlink(missing_ok=True)
		else:
			_replace_config(previous)
	except OSError as exc:
		logger.error("wifi_config_restore_failed", exc_info=exc)


async def set_radio(enabled: bool, allow_offline: bool) -> WifiStatus:
	if not enabled and not allow_offline and wifi_is_only_uplink():
		raise api_error(status.HTTP_409_CONFLICT, "wifi_radio_only_uplink", "")
	if enabled:
		await _enable_radio()
	else:
		await _disable_radio()
	logger.info("wifi_radio_switched", enabled=enabled)
	if enabled:
		await _wait_for_radio_ready()
	return await active_status()


async def _bring_up_pending(ssid: str, password: str) -> _NmcliResult:
	await _run_nmcli("connection", "delete", PENDING_NAME)
	await _run_nmcli(
		"connection",
		"add",
		"type",
		"wifi",
		"ifname",
		WIFI_INTERFACE,
		"con-name",
		PENDING_NAME,
		"ssid",
		ssid,
	)
	if password == "":
		return await _run_nmcli("-w", NMCLI_WAIT_SECONDS, "connection", "up", PENDING_NAME)

	await _run_nmcli("connection", "modify", PENDING_NAME, "wifi-sec.key-mgmt", "wpa-psk")
	await _run_nmcli("connection", "modify", PENDING_NAME, "wifi-sec.psk", password)

	result = await _run_nmcli("-w", NMCLI_WAIT_SECONDS, "connection", "up", PENDING_NAME)
	if result.ok:
		return result

	logger.info("wifi_wpa_psk_failed_trying_sae", ssid=ssid, error=result.stderr.strip())
	await _run_nmcli("connection", "modify", PENDING_NAME, "wifi-sec.key-mgmt", "sae")
	return await _run_nmcli("-w", NMCLI_WAIT_SECONDS, "connection", "up", PENDING_NAME)


async def _rollback(previous_connection: str | None) -> bool:
	"""Delete the pending connection and restore the previous one.

	Returns True only when the previous connection was restored, i.e. the
	cabinet is back on its previous network.
	"""
	await _run_nmcli("connection", "delete", PENDING_NAME)
	if previous_connection is not None and previous_connection != PENDING_NAME:
		restore = await _run_nmcli("-w", NMCLI_WAIT_SECONDS, "connection", "up", previous_connection)
		logger.info(
			"wifi_rollback",
			connection=previous_connection,
			restored=restore.ok,
			error=restore.stderr.strip(),
		)
		return restore.ok
	return False


@router.get(
    "/status",
    response_model=WifiStatus,
    dependencies=[Depends(get_current_user)],
    summary="Read Wi-Fi connection state",
    responses=response_docs(errors=(401, 500)),
)
async def get_wifi_status() -> WifiStatus:
	"""Read Wi-Fi connection state.

	Returns the active wireless SSID, signal, and IP when available. Requires
	authentication. A disconnected state is represented in the body.
	"""
	return await active_status()


async def scan_networks() -> WifiNetworkList:
	await _run_nmcli("dev", "wifi", "rescan")
	result = await _run_nmcli("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list")
	if not result.ok:
		logger.warning("wifi_list_failed", error=result.stderr.strip())
		raise api_error(
			status.HTTP_502_BAD_GATEWAY,
			"wifi_list_failed",
			"",
		)

	strongest: dict[str, WifiNetwork] = {}
	for line in result.stdout.splitlines():
		fields = _split_terse_line(line)
		if len(fields) < 4:
			continue
		ssid = fields[1]
		if ssid == "":
			continue
		signal = int(fields[2]) if fields[2].isdigit() else 0
		network = WifiNetwork(
			ssid=ssid,
			signal=signal,
			security=fields[3] or "open",
			in_use=fields[0] == "*",
		)
		existing = strongest.get(ssid)
		if existing is None:
			strongest[ssid] = network
		elif network.in_use or network.signal > existing.signal:
			# A stronger access point of the connected network keeps the in-use flag.
			strongest[ssid] = network.model_copy(
				update={"in_use": network.in_use or existing.in_use}
			)

	networks = sorted(strongest.values(), key=lambda n: n.signal, reverse=True)
	return WifiNetworkList(networks=networks)


async def perform_connect(requested_ssid: str, password: str) -> WifiConnectResponse:
	ssid = requested_ssid.strip()

	if ssid == "":
		raise api_error(status.HTTP_400_BAD_REQUEST, "wifi_network_required", "")
	previous_connection = await _active_connection_name()
	logger.info("wifi_connect_requested", ssid=ssid, previous=previous_connection)
	# Only a definite "off" counts as turned on here; an unknown state is never switched back.
	turned_radio_on = await _radio_enabled() is False
	restored = False
	try:
		if turned_radio_on:
			await _run_nmcli("radio", "wifi", "on")
			await _wait_for_radio_ready()

		result = await _bring_up_pending(ssid, password)
		current = await active_status()

		persisted = False
		if result.ok and current.connected and current.ssid == ssid:
			# Persist before replacing the saved connection: a failed write takes the rollback path.
			try:
				_write_config(radio="on", ssid=ssid, password=password)
				persisted = True
			except OSError as exc:
				logger.error("wifi_config_write_failed", ssid=ssid, exc_info=exc)
		if persisted:
			await _run_nmcli("connection", "delete", CONNECTION_NAME)
			await _run_nmcli("connection", "modify", PENDING_NAME, "connection.id", CONNECTION_NAME)
			logger.info("wifi_connect_succeeded", ssid=ssid)
			return WifiConnectResponse(
				success=True, ssid=ssid, message=render_sentence("wifi_connected", {"ssid": ssid}), params={"ssid": ssid}
			)

		restored = await _rollback(previous_connection)
	finally:
		# Whatever ended the attempt (failure, exception, cancellation), a radio this call turned
		# on must not stay on when nothing was restored and wifi.cfg does not allow Wi-Fi.
		if turned_radio_on and not restored and not _is_allowed(_read_config()):
			await asyncio.shield(_run_nmcli("radio", "wifi", "off"))
	detail = result.stderr.strip() or "connection did not activate"
	logger.warning(
		"wifi_connect_failed",
		ssid=ssid,
		error=detail,
		rolled_back_to=previous_connection,
		restored=restored,
	)
	if restored:
		raise api_error(
			status.HTTP_502_BAD_GATEWAY,
			"wifi_connect_failed",
			"",
		)
	# Nothing to fall back on: the cabinet is unreachable and the body must
	# say so. The message stays empty so the code's own sentence is what the
	# operator sees.
	raise api_error(
		status.HTTP_502_BAD_GATEWAY,
		"wifi_connect_failed_offline",
		"",
	)


@router.get(
    "/networks",
    response_model=WifiNetworkList,
    dependencies=[Depends(get_current_user)],
    summary="Scan available Wi-Fi networks",
    responses=response_docs(errors=(401, 500, 502)),
)
async def list_wifi_networks() -> WifiNetworkList:
	"""Scan available Wi-Fi networks.

	Scans using NetworkManager and returns visible SSIDs, signal, security, and
	active-network markers. Requires authentication; this can take longer than a cached
	status read.
	"""
	return await scan_networks()


@router.post(
    "/connect",
    response_model=WifiConnectResponse,
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Connect and persist Wi-Fi",
    responses=response_docs(errors=(400, 401, 403, 500, 502)),
)
async def connect_wifi(request: WifiConnectRequest) -> WifiConnectResponse:
	"""Connect and persist Wi-Fi.

	Requires `robot:control`. Creates a pending NetworkManager connection, activates it, and
	writes boot Wi-Fi configuration on success. Failure rolls back the pending connection.
	Changing networks may disconnect the requesting client.
	"""
	return await perform_connect(request.ssid, request.password)


@router.post(
    "/radio",
    response_model=WifiStatus,
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Switch the Wi-Fi radio on or off",
    responses=response_docs(errors=(401, 403, 409, 500)),
)
async def switch_wifi_radio(request: WifiRadioRequest) -> WifiStatus:
	"""Switch the Wi-Fi radio on or off.

	Requires `robot:control`. Off is an rfkill soft block: the radio stops transmitting and the
	state persists across reboots through `wifi.cfg`; the saved network is kept for the next
	on. Turning it off returns `409` with `wifi_radio_only_uplink` when Wi-Fi carries the only
	route to the internet, since that disconnects the machine from the relay, unless
	`allow_offline` is set by someone at the machine.
	"""
	return await set_radio(request.enabled, request.allow_offline)

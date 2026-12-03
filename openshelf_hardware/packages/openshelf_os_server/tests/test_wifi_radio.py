from pathlib import Path

import pytest
from httpx import AsyncClient

from openshelf_os_server.routers import onboarding, wifi
from openshelf_os_server.routers.wifi import _NmcliResult

ROUTE_HEADER = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"


def _route(iface: str, metric: int) -> str:
	return f"{iface}\t00000000\t0112940A\t0003\t0\t0\t{metric}\t00000000\t0\t0\t0\n"


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
	"""A fake NetworkManager whose radio and Wi-Fi link live in a dict."""
	state = {"radio": "disabled", "calls": [], "connected": None}
	monkeypatch.setattr(wifi, "CONFIG_FILE", tmp_path / "wifi.cfg")
	monkeypatch.setattr(wifi, "ROUTE_TABLE", tmp_path / "route")
	(tmp_path / "route").write_text(ROUTE_HEADER)

	async def fake(*args: str) -> _NmcliResult:
		state["calls"].append(args)
		if args == ("radio", "wifi") and state.get("fail_radio_query", 0) > 0:
			state["fail_radio_query"] -= 1
			return _NmcliResult(124, "", "timed out")
		if args == ("radio", "wifi"):
			return _NmcliResult(0, state["radio"] + "\n", "")
		if args == ("radio", "wifi", "off"):
			state["cfg_at_off"] = (tmp_path / "wifi.cfg").read_text() if (tmp_path / "wifi.cfg").exists() else None
			if state.get("fail_off"):
				return _NmcliResult(1, "", "rfkill busy")
		if args[:2] == ("radio", "wifi"):
			state["radio"] = "enabled" if args[2] == "on" else "disabled"
			return _NmcliResult(0, "", "")
		if args == ("-t", "-f", "DEVICE,STATE", "device"):
			wlan = "disconnected" if state["radio"] == "enabled" else "unavailable"
			return _NmcliResult(0, f"eth0:connected\nwlan0:{wlan}\n", "")
		if args == ("-t", "-f", "NAME,DEVICE", "connection", "show", "--active") and state.get("previous"):
			return _NmcliResult(0, f"{state['previous']}:wlan0\n", "")
		if args[:3] == ("connection", "add", "type") and state.get("raise_on_add"):
			raise ValueError("embedded null byte")
		if args == ("-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"):
			ssid = state["connected"]
			return _NmcliResult(0, f"yes:{ssid}:70\n" if ssid else "", "")
		if args == ("-w", "30", "connection", "up", "opshelf-wifi-pending") and state.get("fail_connect"):
			return _NmcliResult(1, "", "Secrets were required")
		if args[:4] == ("-w", "30", "connection", "up"):
			state["connected"] = "Site"
		return _NmcliResult(0, "", "")

	monkeypatch.setattr(wifi, "_run_nmcli", fake)
	state["dir"] = tmp_path
	return state


def _routes(state: dict, *routes: tuple[str, int]) -> None:
	(state["dir"] / "route").write_text(ROUTE_HEADER + "".join(_route(i, m) for i, m in routes))


@pytest.mark.anyio
async def test_radio_off_keeps_the_saved_network(client: AsyncClient, radio: dict) -> None:
	radio["radio"] = "enabled"
	(radio["dir"] / "wifi.cfg").write_text("ssid=Site\npassword=secret\nprefer_5ghz=1\n")
	_routes(radio, ("eth1", 101))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 200, response.text
	assert response.json()["radio_enabled"] is False
	assert response.json()["configured"] is False
	assert ("radio", "wifi", "off") in radio["calls"]
	assert (radio["dir"] / "wifi.cfg").read_text() == "radio=off\nssid=Site\npassword=secret\nprefer_5ghz=1\n"


@pytest.mark.anyio
async def test_radio_off_refused_when_wifi_is_the_only_uplink(client: AsyncClient, radio: dict) -> None:
	radio["radio"] = "enabled"
	_routes(radio, ("wlan0", 600))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 409
	assert response.json()["detail"]["code"] == "wifi_radio_only_uplink"
	assert ("radio", "wifi", "off") not in radio["calls"]
	assert radio["radio"] == "enabled"


@pytest.mark.anyio
async def test_radio_off_refused_when_ethernet_has_no_internet(client: AsyncClient, radio: dict) -> None:
	# NetworkManager's connectivity penalty: the wired route is there but reaches nothing
	radio["radio"] = "enabled"
	_routes(radio, ("wlan0", 600), ("eth1", 20100))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 409


@pytest.mark.anyio
async def test_radio_off_allowed_alongside_a_working_ethernet(client: AsyncClient, radio: dict) -> None:
	radio["radio"] = "enabled"
	_routes(radio, ("eth1", 100), ("wlan0", 600))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 200, response.text
	assert radio["radio"] == "disabled"


@pytest.mark.anyio
async def test_radio_off_allowed_offline_on_request(client: AsyncClient, radio: dict) -> None:
	radio["radio"] = "enabled"
	_routes(radio, ("wlan0", 600))

	response = await client.post("/api/wifi/radio", json={"enabled": False, "allow_offline": True})

	assert response.status_code == 200, response.text
	assert radio["radio"] == "disabled"


@pytest.mark.anyio
async def test_radio_switch_fails_and_reverts_when_the_config_cannot_be_saved(
	client: AsyncClient, radio: dict
) -> None:
	# An unreadable wifi.cfg must not be rewritten from nothing (it would drop the credentials)
	radio["radio"] = "enabled"
	(radio["dir"] / "wifi.cfg").mkdir()
	_routes(radio, ("eth1", 100))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 500
	assert response.json()["detail"]["code"] == "wifi_radio_failed"
	assert radio["radio"] == "enabled"


@pytest.mark.anyio
async def test_radio_on_creates_the_config_and_waits_for_the_adapter(client: AsyncClient, radio: dict) -> None:
	response = await client.post("/api/wifi/radio", json={"enabled": True})

	assert response.status_code == 200, response.text
	assert response.json()["radio_enabled"] is True
	assert response.json()["configured"] is False
	assert (radio["dir"] / "wifi.cfg").read_text() == "radio=on\n"
	assert ("-t", "-f", "DEVICE,STATE", "device") in radio["calls"]


@pytest.mark.anyio
@pytest.mark.parametrize(
	("config", "configured"),
	[
		# machines configured before the radio key keep Wi-Fi preselected
		("ssid=Site\npassword=secret\n", True),
		("radio=off\nssid=Site\npassword=secret\n", False),
		("radio=on\n", False),
	],
)
async def test_status_reports_whether_a_network_was_chosen(
	client: AsyncClient, radio: dict, config: str, configured: bool
) -> None:
	(radio["dir"] / "wifi.cfg").write_text(config)

	response = await client.get("/api/wifi/status")

	assert response.status_code == 200
	assert response.json()["configured"] is configured


@pytest.mark.anyio
async def test_connect_turns_the_radio_on_and_keeps_other_keys(client: AsyncClient, radio: dict) -> None:
	(radio["dir"] / "wifi.cfg").write_text("radio=off\nprefer_5ghz=0\n")

	response = await client.post("/api/wifi/connect", json={"ssid": "Site", "password": "secret"})

	assert response.status_code == 200, response.text
	assert radio["radio"] == "enabled"
	assert (radio["dir"] / "wifi.cfg").read_text() == "radio=on\nssid=Site\npassword=secret\nprefer_5ghz=0\n"


@pytest.mark.anyio
async def test_failed_connect_turns_the_radio_it_enabled_back_off(client: AsyncClient, radio: dict) -> None:
	radio["fail_connect"] = True
	(radio["dir"] / "wifi.cfg").write_text("radio=off\n")

	response = await client.post("/api/wifi/connect", json={"ssid": "Site", "password": "wrong"})

	assert response.status_code == 502
	assert ("radio", "wifi", "on") in radio["calls"]
	assert radio["radio"] == "disabled"
	assert (radio["dir"] / "wifi.cfg").read_text() == "radio=off\n"


@pytest.mark.anyio
async def test_failed_radio_query_is_not_read_as_off_by_a_failed_connect(client: AsyncClient, radio: dict) -> None:
	# A Wi-Fi-only machine: the radio query times out, the connect fails, the old network is restored
	radio["radio"] = "enabled"
	radio["fail_radio_query"] = 1
	radio["fail_connect"] = True
	radio["previous"] = "opshelf-wifi"
	(radio["dir"] / "wifi.cfg").write_text("radio=on\nssid=Site\npassword=secret\n")

	response = await client.post("/api/wifi/connect", json={"ssid": "Other", "password": "wrong"})

	assert response.status_code == 502
	assert ("radio", "wifi", "off") not in radio["calls"]
	assert radio["radio"] == "enabled"


@pytest.mark.anyio
async def test_exception_after_the_radio_came_on_still_switches_it_off(radio: dict) -> None:
	radio["raise_on_add"] = True
	(radio["dir"] / "wifi.cfg").write_text("radio=off\n")

	with pytest.raises(ValueError):
		await wifi.perform_connect("Site", "secret")

	assert ("radio", "wifi", "on") in radio["calls"]
	assert radio["radio"] == "disabled"


@pytest.mark.anyio
async def test_disabling_persists_radio_off_before_switching_it(client: AsyncClient, radio: dict) -> None:
	# netroles treats "allowed + radio off" as a boot wait; wifi.cfg must already say off by then
	radio["radio"] = "enabled"
	(radio["dir"] / "wifi.cfg").write_text("ssid=Site\npassword=secret\n")
	_routes(radio, ("eth1", 100))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 200, response.text
	assert radio["cfg_at_off"] == "radio=off\nssid=Site\npassword=secret\n"


@pytest.mark.anyio
async def test_failed_switch_off_restores_the_previous_config(client: AsyncClient, radio: dict) -> None:
	radio["radio"] = "enabled"
	radio["fail_off"] = True
	(radio["dir"] / "wifi.cfg").write_text("ssid=Site\npassword=secret\n")
	_routes(radio, ("eth1", 100))

	response = await client.post("/api/wifi/radio", json={"enabled": False})

	assert response.status_code == 500
	assert (radio["dir"] / "wifi.cfg").read_text() == "ssid=Site\npassword=secret\n"
	assert radio["radio"] == "enabled"


@pytest.mark.anyio
async def test_onboarding_may_go_offline_from_the_machine(
	unauthenticated_client: AsyncClient, radio: dict
) -> None:
	onboarding._write_onboarding_state(onboarding.ONBOARDING_PENDING)
	try:
		radio["radio"] = "enabled"
		_routes(radio, ("wlan0", 600))

		response = await unauthenticated_client.post("/api/onboarding/wifi/radio", json={"enabled": False})

		assert response.status_code == 200, response.text
		assert radio["radio"] == "disabled"
	finally:
		onboarding._write_onboarding_state(onboarding.ONBOARDING_COMPLETED)


@pytest.mark.anyio
@pytest.mark.parametrize(
	("config", "standby"),
	[
		# allowed but off: the device's role service has Wi-Fi on standby for ethernet
		("ssid=Site\npassword=secret\n", True),
		("radio=off\nssid=Site\npassword=secret\n", False),
		(None, False),
	],
)
async def test_status_reports_standby_only_when_wifi_is_allowed(
	client: AsyncClient, radio: dict, config: str | None, standby: bool
) -> None:
	if config is not None:
		(radio["dir"] / "wifi.cfg").write_text(config)

	response = await client.get("/api/wifi/status")

	assert response.status_code == 200
	assert response.json()["standby"] is standby

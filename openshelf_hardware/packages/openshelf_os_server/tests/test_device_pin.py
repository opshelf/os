from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from openshelf_os_server.core.device_pin import compute_pin, current_window, device_pin_matches
from openshelf_os_server.main import _ensure_recovery_user
from openshelf_os_server.settings import RECOVERY_SYSTEM_USER_EMAIL

# Cross-language vector shared with the fleet dashboard helper
# (fleet/pin/pin_server.py): the same key, device id and window must produce
# this PIN in both implementations, or devices and the dashboard disagree.
TEST_KEY = b"test-fleet-key"
TEST_DEVICE_ID = "9d7d06c9"
TEST_WINDOW = 29252360
TEST_PIN = "7600"


@pytest.fixture
def device_pin_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	(tmp_path / "fleet_key").write_bytes(TEST_KEY)
	monkeypatch.setenv("DEVICE_PIN_KEY", str(tmp_path / "fleet_key"))
	# get_device_id() resolves DEVICE_ID env first; same source the dashboard sees.
	monkeypatch.setenv("DEVICE_ID", TEST_DEVICE_ID)


def test_compute_pin_matches_shared_vector() -> None:
	assert compute_pin(TEST_KEY, TEST_DEVICE_ID, TEST_WINDOW) == TEST_PIN
	assert current_window(TEST_WINDOW * 60 + 59) == TEST_WINDOW


def test_key_file_with_trailing_newline_matches_stripped_vector(
	monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
	# OpenSSH key files always end with a newline and manual edits easily strip
	# or add one. The key participates in the digest with surrounding whitespace
	# stripped (matching the fleet dashboard helper), so raw digest from the
	# newline-terminated bytes would diverge while the stripped key stays 7600.
	key_file = tmp_path / "fleet_key"
	key_file.write_bytes(TEST_KEY + b"\n")
	monkeypatch.setenv("DEVICE_PIN_KEY", str(key_file))
	monkeypatch.setenv("DEVICE_ID", TEST_DEVICE_ID)

	digest_key = key_file.read_bytes()
	assert digest_key != TEST_KEY  # fixture really is newline-terminated
	assert compute_pin(digest_key, TEST_DEVICE_ID, TEST_WINDOW) != TEST_PIN
	assert compute_pin(digest_key.strip(), TEST_DEVICE_ID, TEST_WINDOW) == TEST_PIN
	assert device_pin_matches(TEST_PIN, now=TEST_WINDOW * 60 + 1) is True


def test_device_pin_accepts_only_the_current_window(device_pin_env: None) -> None:
	now = TEST_WINDOW * 60 + 1
	assert device_pin_matches(TEST_PIN, now=now) is True
	# Exact windows: no clock-skew tolerance, so a leaked PIN dies on the minute.
	assert device_pin_matches(TEST_PIN, now=now + 60) is False
	assert device_pin_matches(TEST_PIN, now=now - 60) is False


def test_device_pin_disabled_without_a_key(
	monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
	monkeypatch.setenv("DEVICE_PIN_KEY", str(tmp_path / "missing-key"))
	monkeypatch.setenv("DEVICE_ID", TEST_DEVICE_ID)
	assert device_pin_matches(TEST_PIN, now=TEST_WINDOW * 60) is False


def test_device_pin_rejects_non_ascii_digit_strings(device_pin_env: None) -> None:
	# Four-character non-ASCII digit strings used to reach hmac.compare_digest
	# and raise TypeError (unhandled 500, no record_failure); they must be False.
	assert device_pin_matches("\u0660\u0661\u0662\u0663") is False  # Arabic-Indic digits
	assert device_pin_matches("\u00b2\u00b2\u00b2\u00b2") is False  # superscript two


@pytest.mark.asyncio
async def test_device_pin_logs_in_as_the_hidden_recovery_account(
	unauthenticated_client: httpx.AsyncClient,
	device_pin_env: None,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	await _ensure_recovery_user()
	# Freeze only the window clock; tokens and backoff use datetime/monotonic.
	monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)

	response = await unauthenticated_client.post(
		"/api/auth/login/json",
		json={"identifier": "admin@opshelf.com", "pin": TEST_PIN},
	)
	assert response.status_code == 200

	me = await unauthenticated_client.get(
		"/api/auth/me",
		headers={"Authorization": f"Bearer {response.json()['access_token']}"},
	)
	assert me.status_code == 200
	assert me.json()["email"] == RECOVERY_SYSTEM_USER_EMAIL

	# The account stays out of the card listings regular users see.
	users = await unauthenticated_client.get("/api/auth/users")
	assert users.status_code == 200
	assert all(row["email"] != RECOVERY_SYSTEM_USER_EMAIL for row in users.json())

	# A wrong PIN still takes the normal failed-login path.
	wrong = await unauthenticated_client.post(
		"/api/auth/login/json",
		json={"identifier": "admin@opshelf.com", "pin": "0000"},
	)
	assert wrong.status_code == 401


@pytest.mark.asyncio
async def test_operator_pin_login_is_unchanged_by_the_device_pin_path(
	unauthenticated_client: httpx.AsyncClient,
	device_pin_env: None,
) -> None:
	response = await unauthenticated_client.post(
		"/api/auth/login/json",
		json={"identifier": "admin@opshelf.com", "pin": "1234"},
	)
	assert response.status_code == 200

	me = await unauthenticated_client.get(
		"/api/auth/me",
		headers={"Authorization": f"Bearer {response.json()['access_token']}"},
	)
	assert me.status_code == 200
	assert me.json()["email"] == "admin@opshelf.com"

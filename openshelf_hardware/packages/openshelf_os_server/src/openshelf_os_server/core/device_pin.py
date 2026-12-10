"""Rotating recovery PIN derived from the shared fleet key.

The PIN is a deterministic function of the device id and the fleet_shared key:
the fleet dashboard shows it to engineers and the device verifies it at login,
without storing a second secret. The window is one minute with no clock-skew
tolerance, so a leaked PIN stops working on the minute (team decision).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Optional

from .logging_config import get_logger

logger = get_logger(__name__)

WINDOW_SECONDS = 60
_MESSAGE_LABEL = "opshelf-device-pin-v1"
KEY_PATH_ENV = "DEVICE_PIN_KEY"
DEFAULT_KEY_PATH = "/etc/opshelf/fleet_key"
DEVICE_ID_PATH_ENV = "DEVICE_ID_FILE"
DEFAULT_DEVICE_ID_PATH = "/etc/opshelf/device-id"


def current_window(epoch_seconds: Optional[float] = None) -> int:
	if epoch_seconds is None:
		epoch_seconds = time.time()
	return int(epoch_seconds // WINDOW_SECONDS)


def compute_pin(key: bytes, device_id: str, window: int) -> str:
	message = f"{_MESSAGE_LABEL}|{device_id}|{window}".encode()
	digest = hmac.new(key, message, hashlib.sha256).hexdigest()
	return f"{int(digest, 16) % 10000:04d}"


def _read_file(env_name: str, default_path: str) -> Optional[bytes]:
	path = Path(os.getenv(env_name, default_path))
	try:
		if path.is_file() is False:
			return None
		return path.read_bytes()
	except OSError as exc:
		logger.warning("device_pin_file_unreadable", path_env=env_name, exc_info=exc)
		return None


def device_pin_matches(candidate: str, now: Optional[float] = None) -> bool:
	"""True when candidate is this device's PIN for the current one-minute window."""
	# Only ASCII decimal digits: isdigit() also accepts non-ASCII digit strings
	# (Arabic-Indic, superscripts), which hmac.compare_digest rejects with TypeError.
	if (
		len(candidate) != 4
		or candidate.isascii() is False
		or candidate.isdecimal() is False
	):
		return False
	key = _read_file(KEY_PATH_ENV, DEFAULT_KEY_PATH)
	if key is None or not key:
		return False
	device_id_raw = _read_file(DEVICE_ID_PATH_ENV, DEFAULT_DEVICE_ID_PATH)
	if device_id_raw is None:
		return False
	device_id = device_id_raw.decode("utf-8", errors="replace").strip().lower()
	if not device_id:
		return False
	expected = compute_pin(key, device_id, current_window(now))
	return hmac.compare_digest(expected, candidate)

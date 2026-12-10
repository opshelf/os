"""Rotating recovery PIN derived from the shared fleet key.

The PIN is a deterministic function of the device id and the fleet_shared key:
the fleet dashboard shows it to engineers and the device verifies it at login,
without storing a second secret. The window is one minute with no clock-skew
tolerance, so a leaked PIN stops working on the minute (team decision).

The fleet key participates in the digest with surrounding whitespace stripped,
matching the fleet dashboard helper: an OpenSSH-style key file always ends with
a newline and manual edits easily strip or add one, so a digest computed from
raw bytes would disagree with the dashboard and fail every window.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path

from openshelf_os.device import get_device_id

from .logging_config import get_logger

logger = get_logger(__name__)

WINDOW_SECONDS = 60
_MESSAGE_LABEL = "opshelf-device-pin-v1"
KEY_PATH_ENV = "DEVICE_PIN_KEY"
DEFAULT_KEY_PATH = "/run/secrets/fleet_key"


def current_window(epoch_seconds: float | None = None) -> int:
    if epoch_seconds is None:
        epoch_seconds = time.time()
    return int(epoch_seconds // WINDOW_SECONDS)


def compute_pin(key: bytes, device_id: str, window: int) -> str:
    message = f"{_MESSAGE_LABEL}|{device_id}|{window}".encode()
    digest = hmac.new(key, message, hashlib.sha256).hexdigest()
    return f"{int(digest, 16) % 10000:04d}"


# Recovery-disabled devices (no key file) hit the missing-key path on every
# mistyped PIN: the info event is emitted once per process, but the key read
# stays per call so a key provisioned later takes effect without a restart.
_key_unavailable_logged = False
# One warning per distinct OSError instead of one per call.
_key_error_signatures: set[str] = set()


def _read_fleet_key() -> bytes | None:
    global _key_unavailable_logged
    path = Path(os.getenv(KEY_PATH_ENV, DEFAULT_KEY_PATH))
    try:
        if path.is_file() is False:
            key: bytes | None = None
        else:
            # Surrounding whitespace is stripped so a trailing newline in the key file
            # does not change the digest, matching the fleet dashboard helper.
            key = path.read_bytes().strip()
            # A truncated or zero-byte provisioning leaves an empty or
            # whitespace-only file: strip() is falsy and the key is unusable,
            # so it takes the same unavailable path as a missing file.
            if not key:
                key = None
        if key is None:
            if _key_unavailable_logged is False:
                _key_unavailable_logged = True
                logger.info("device_pin_key_unavailable", path=str(path))
            return None
        return key
    except OSError as exc:
        signature = f"{type(exc).__name__}: {exc}"
        if signature not in _key_error_signatures:
            _key_error_signatures.add(signature)
            logger.warning("device_pin_key_unavailable", path=str(path), exc_info=exc)
        return None


def device_pin_matches(candidate: str, now: float | None = None) -> bool:
    """True when candidate is this device's PIN for the current one-minute window."""
    # Only ASCII decimal digits: isdigit() also accepts non-ASCII digit strings
    # (Arabic-Indic, superscripts), which hmac.compare_digest rejects with TypeError.
    if (
        len(candidate) != 4
        or candidate.isascii() is False
        or candidate.isdecimal() is False
    ):
        return False
    key = _read_fleet_key()
    if key is None or not key:
        return False
    # Same resolution as the fleet dashboard sees (DEVICE_ID env, file, hostname),
    # already normalized by get_device_id().
    device_id = get_device_id()
    expected = compute_pin(key, device_id, current_window(now))
    return hmac.compare_digest(expected, candidate)

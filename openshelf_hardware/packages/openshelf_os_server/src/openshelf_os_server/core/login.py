"""Private operator-login identity, barcode and retry helpers."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from argon2 import PasswordHasher
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..database.models import RobotEvent, User
from .auth import AuthService
from .event_log import read_robot_events
from .logging_config import get_logger

logger = get_logger(__name__)

_DUMMY_PIN_HASH = PasswordHasher().hash(secrets.token_urlsafe(16))
_MAX_BACKOFF_ENTRIES = 1024
_MAX_BACKOFF_SECONDS = 60
LOGIN_BARCODE_PREFIX = "USR-"
LOGIN_BARCODE_RANDOM_DIGITS = 24
SCAN_TOKEN_TTL_S = 60
SCAN_EVENT_MAX_AGE_S = 120
SCAN_STREAM_POLL_S = 0.25
SCAN_STREAM_PAGE_LIMIT = 500


def credential_backoff_key(value: str) -> str:
    """Return a non-reversible, bounded-size key for one supplied credential."""
    return hashlib.sha256(value.strip().casefold().encode("utf-8")).hexdigest()


class LoginBackoff:
    """Small process-local exponential backoff keyed by supplied credentials."""

    def __init__(self) -> None:
        self._failures: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def retry_after(self, key: str) -> int:
        state = self._failures.get(key)
        if state is None:
            return 0
        remaining = state[1] - time.monotonic()
        return max(0, int(remaining + 0.999))

    def record_failure(self, key: str) -> int:
        previous = self._failures.pop(key, None)
        failure_count = 1 if previous is None else previous[0] + 1
        delay = min(_MAX_BACKOFF_SECONDS, 2 ** (failure_count - 1))
        self._failures[key] = (failure_count, time.monotonic() + delay)
        while len(self._failures) > _MAX_BACKOFF_ENTRIES:
            self._failures.popitem(last=False)
        return delay

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)

    def reset(self) -> None:
        """Clear state for deterministic tests."""
        self._failures.clear()


login_backoff = LoginBackoff()


async def _oldest_match_or_ambiguity(
    db: AsyncSession,
    stmt: Select[tuple[User]],
    branch: str,
    ambiguous: Literal["first", "error"],
) -> User | None:
    """Resolve one exact-match branch, deciding what a duplicate row means.

    `"error"` keeps the scalar contract: more than one active row raises
    `MultipleResultsFound`. `"first"` signs in as the oldest row and warns once.
    """
    result = await db.execute(stmt.order_by(User.id))
    if ambiguous == "error":
        return result.scalars().one_or_none()

    rows = list(result.scalars().all())
    if len(rows) > 1:
        # Only ids and counts: the matched identifier is a credential and never logged.
        logger.warning(
            "duplicate_identifier_rows",
            branch=branch,
            user_ids=[int(row.id) for row in rows],
            count=len(rows),
        )
    return rows[0] if rows else None


async def resolve_identifier(
    db: AsyncSession,
    identifier: str,
    *,
    ambiguous: Literal["first", "error"] = "first",
) -> User | None:
    """Resolve an exact email, unique full name, or assigned login barcode.

    A legacy database can hold two active rows for one email address or one
    barcode. `ambiguous` decides what that means for those two branches:
    `"first"` (the person-facing login) signs in as the oldest row and logs one
    `duplicate_identifier_rows` warning, `"error"` (the break-glass recovery
    lookup) raises `MultipleResultsFound` instead of authenticating an arbitrary
    row. The full-name branch keeps rejecting ambiguous names either way.
    """
    normalized = identifier.strip()
    if not normalized:
        return None

    active = (
        select(User)
        .options(selectinload(User.role), selectinload(User.access_level))
        .where(User.is_active)
    )
    # An exact email may name a system user: the dev UI signs in as the developer system user
    # by email. Barcode and name matching stay limited to people.
    user = await _oldest_match_or_ambiguity(
        db,
        active.where(func.lower(User.email) == normalized.casefold()),
        "email",
        ambiguous,
    )
    if user is not None:
        return user

    base = active.where(~User.is_system)

    user = await _oldest_match_or_ambiguity(
        db, base.where(User.login_barcode == normalized), "barcode", ambiguous
    )
    if user is not None:
        return user

    full_name = func.lower(func.trim(User.first_name + " " + User.last_name))
    result = await db.execute(base.where(full_name == normalized.casefold()))
    users = list(result.scalars().all())
    return users[0] if len(users) == 1 else None


async def resolve_login_barcode(db: AsyncSession, barcode: str) -> User | None:
    stmt = (
        select(User)
        .options(selectinload(User.role), selectinload(User.access_level))
        .where(User.login_barcode == barcode, User.is_active, ~User.is_system)
    )
    # The scan path has no break-glass caller, so a duplicate barcode resolves to the
    # oldest row with the same warning the identifier login emits.
    return await _oldest_match_or_ambiguity(db, stmt, "barcode_scan", "first")


async def resolve_scan_token(
    db: AsyncSession,
    auth_service: AuthService,
    token: str,
    *,
    now: datetime | None = None,
) -> str | None:
    """Resolve a scan token through its recent durable scanner event."""
    seq = auth_service.decode_scan_token(token)
    if seq is None:
        return None
    event = await db.get(RobotEvent, seq)
    if event is None:
        return None
    payload = event.payload if isinstance(event.payload, dict) else {}
    barcode = payload.get("payload")
    if payload.get("kind") != "label_scanned" or not isinstance(barcode, str):
        return None
    created_at = event.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    if current - created_at > timedelta(seconds=SCAN_EVENT_MAX_AGE_S):
        return None
    return barcode.strip() or None


def scan_frame(event: RobotEvent, auth_service: AuthService) -> dict[str, Any] | None:
    """Build a public token-only frame for one committed scanner event."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    barcode = payload.get("payload")
    if (
        payload.get("kind") != "label_scanned"
        or not isinstance(barcode, str)
        or not barcode.strip()
    ):
        return None
    return {
        "scan_token": auth_service.create_scan_token(event.seq, SCAN_TOKEN_TTL_S),
        "expires_in": SCAN_TOKEN_TTL_S,
    }


async def scan_token_frames(
    auth_service: AuthService,
    start_seq: int,
    *,
    poll_s: float = SCAN_STREAM_POLL_S,
    read: Callable[[int, int], Awaitable[list[RobotEvent]]] = read_robot_events,
) -> AsyncIterator[dict[str, Any]]:
    """Yield token-only frames for scanner events committed after ``start_seq``."""
    cursor = start_seq
    while True:
        rows = await read(cursor, SCAN_STREAM_PAGE_LIMIT)
        for row in rows:
            cursor = row.seq
            frame = scan_frame(row, auth_service)
            if frame is not None:
                yield frame
        if len(rows) < SCAN_STREAM_PAGE_LIMIT:
            await asyncio.sleep(poll_s)


def verify_pin_or_dummy(
    auth_service: AuthService,
    pin: str,
    user: User | None,
) -> bool:
    """Spend one Argon2 verification even when identity resolution failed."""
    return auth_service.verify_pin(
        pin, user.pin_hash if user is not None else _DUMMY_PIN_HASH
    )


def generate_login_barcode() -> str:
    """Return a new high-entropy, printable Code 128 login barcode value."""
    digits = "".join(
        secrets.choice("0123456789") for _ in range(LOGIN_BARCODE_RANDOM_DIGITS)
    )
    return f"{LOGIN_BARCODE_PREFIX}{digits}"

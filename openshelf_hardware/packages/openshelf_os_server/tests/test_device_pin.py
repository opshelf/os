from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from openshelf_os_server.core import device_pin
from openshelf_os_server.core.auth import AuthService
from openshelf_os_server.core.device_pin import (
    compute_pin,
    current_window,
    device_pin_matches,
)
from openshelf_os_server.core.login import resolve_login_barcode
from openshelf_os_server.database.models import AuditLog, Role, User
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.main import _ensure_recovery_user
from openshelf_os_server.routers import auth_deps
from openshelf_os_server.settings import (
    DEVELOPER_SYSTEM_USER_EMAIL,
    RECOVERY_SYSTEM_USER_EMAIL,
    get_settings,
)
from sqlalchemy import delete, select, text
from test_init_orchestration import _clear_recovery_rows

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


@pytest.mark.parametrize(
    "content", [b"", b" \t\n "], ids=["zero-byte", "whitespace-only"]
)
def test_device_pin_disabled_with_an_empty_or_whitespace_key_file(
    content: bytes,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A truncated or zero-byte provisioning leaves an empty or whitespace-only
    # key file: read_bytes().strip() is falsy. The key must take the missing-key
    # path instead of silently minting PINs that 401 every login with no log
    # line explaining it.
    key_file = tmp_path / "fleet_key"
    key_file.write_bytes(content)
    monkeypatch.setenv("DEVICE_PIN_KEY", str(key_file))
    monkeypatch.setenv("DEVICE_ID", TEST_DEVICE_ID)
    # The once-per-process flag is process-wide: reset it so the log assertion
    # holds under any test order (pytest --random-order).
    monkeypatch.setattr(device_pin, "_key_unavailable_logged", False)
    # The PIN an empty key would mint, were it ever digested.
    empty_key_pin = compute_pin(b"", TEST_DEVICE_ID, TEST_WINDOW)
    with caplog.at_level(logging.INFO, logger="openshelf_os_server.core.device_pin"):
        assert device_pin_matches(empty_key_pin, now=TEST_WINDOW * 60 + 1) is False
        assert device_pin_matches(TEST_PIN, now=TEST_WINDOW * 60 + 1) is False
        unavailable = [
            record
            for record in caplog.records
            if record.getMessage() == "device_pin_key_unavailable"
        ]
        # Unavailable is logged once per process, not once per call.
        assert len(unavailable) == 1


def test_device_pin_rejects_non_ascii_digit_strings(device_pin_env: None) -> None:
    # Four-character non-ASCII digit strings used to reach hmac.compare_digest
    # and raise TypeError (unhandled 500, no record_failure); they must be False.
    assert (
        device_pin_matches("\u0660\u0661\u0662\u0663") is False
    )  # Arabic-Indic digits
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


@pytest.mark.asyncio
async def test_operator_pin_equal_to_the_window_pin_authenticates_the_operator(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Freeze the window clock so TEST_PIN is the current device PIN, then give
    # the seeded operator that same PIN as their own. The operator verify runs
    # first, so the login must land on the operator, not the recovery account.
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)
    assert device_pin_matches(TEST_PIN) is True

    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)
    async with AsyncSessionLocal() as db:
        admin = (
            await db.execute(select(User).filter(User.email == "admin@opshelf.com"))
        ).scalar_one()
        original_pin_hash = admin.pin_hash
        admin.pin_hash = auth.hash_pin(TEST_PIN)
        await db.commit()
    try:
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
        assert me.json()["email"] == "admin@opshelf.com"
        assert me.json()["email"] != RECOVERY_SYSTEM_USER_EMAIL
    finally:
        async with AsyncSessionLocal() as db:
            admin = (
                await db.execute(select(User).filter(User.email == "admin@opshelf.com"))
            ).scalar_one()
            admin.pin_hash = original_pin_hash
            await db.commit()


@pytest.mark.asyncio
async def test_correct_device_pin_with_an_unresolvable_identifier_is_rejected(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The device-PIN path only break-glasses for an identifier that resolved to
    # a user row; an unknown identifier carrying the correct device PIN must
    # fail and keep accumulating record_failure on its own bucket.
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)
    assert device_pin_matches(TEST_PIN) is True

    response = await unauthenticated_client.post(
        "/api/auth/login/json",
        json={"identifier": "stranger@opshelf.com", "pin": TEST_PIN},
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "login_failed"
    # First failure on this identifier's bucket answers Retry-After 1, proving
    # the miss was recorded instead of a fresh bucket minted per guess.
    assert response.headers["Retry-After"] == "1"


@pytest.mark.asyncio
async def test_device_pin_login_without_an_active_recovery_user_returns_503(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)

    # The seeded_db fixture never resets users, so an earlier test may have
    # left a recovery row behind. Clear it to pin the row-absent shape this
    # case covers; deactivating an existing row instead would make the
    # covered branch depend on session order.
    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        await db.commit()

    # A resolvable identifier with the correct device PIN, but no recovery
    # row at all, answers 503 recovery_user_missing.
    response = await unauthenticated_client.post(
        "/api/auth/login/json",
        json={"identifier": "admin@opshelf.com", "pin": TEST_PIN},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "recovery_user_missing"


@pytest.mark.asyncio
async def test_device_pin_login_with_ambiguous_recovery_case_variants_returns_503(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The startup repair skips an ambiguous pair of case variants of the
    # reserved address (it logs recovery_user_case_variants_ambiguous and
    # leaves the rows untouched), so a field database can hold both. The
    # break-glass recovery lookup must then answer the documented 503
    # recovery_user_missing instead of crashing into a 500 db_error, and the
    # distinct ambiguous warning it logs must carry the traceback so the
    # journal keeps it under the request's correlation id.
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)
    assert device_pin_matches(TEST_PIN) is True

    variant_email = "Recovery@opshelf.com"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        for email in (variant_email, RECOVERY_SYSTEM_USER_EMAIL):
            row = User(
                email=email,
                first_name="Former",
                last_name="Owner",
                pin_hash=auth.hash_pin("4321"),
                role_id=operator_role_id,
                is_active=True,
                is_system=False,
            )
            db.add(row)
            await db.flush()
        await db.commit()

    try:
        with caplog.at_level(
            logging.WARNING, logger="openshelf_os_server.routers.auth"
        ):
            response = await unauthenticated_client.post(
                "/api/auth/login/json",
                json={"identifier": "admin@opshelf.com", "pin": TEST_PIN},
            )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "recovery_user_missing"
        ambiguous = [
            record
            for record in caplog.records
            if record.getMessage() == "recovery_user_ambiguous_on_device_pin_login"
        ]
        assert len(ambiguous) == 1
        assert "Traceback (most recent call last)" in ambiguous[0].exception
        # The missing-user warning claims the wrong thing while two rows
        # exist; only the genuinely missing or non-system case logs it.
        missing = [
            record
            for record in caplog.records
            if record.getMessage() == "recovery_user_missing_on_device_pin_login"
        ]
        assert missing == []
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.asyncio
async def test_device_pin_login_with_a_deactivated_recovery_row_returns_503(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # resolve_identifier only returns active rows, so a deactivated canonical
    # recovery row resolves to None on the break-glass lookup and answers the
    # documented 503 recovery_user_missing, the same leg as the absent row.
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)
    assert device_pin_matches(TEST_PIN) is True

    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        admin_role_id = (
            await db.execute(select(Role.id).where(Role.name == "admin"))
        ).scalar_one()
        db.add(
            User(
                email=RECOVERY_SYSTEM_USER_EMAIL,
                first_name="Recovery",
                last_name="Account",
                pin_hash=auth.hash_pin("0000"),
                role_id=admin_role_id,
                is_active=False,
                is_system=True,
            )
        )
        await db.commit()

    try:
        response = await unauthenticated_client.post(
            "/api/auth/login/json",
            json={"identifier": "admin@opshelf.com", "pin": TEST_PIN},
        )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "recovery_user_missing"
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.asyncio
async def test_device_pin_login_with_a_person_owned_recovery_row_returns_503(
    unauthenticated_client: httpx.AsyncClient,
    device_pin_env: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A canonical-address row the startup repair never reclaimed (still
    # person-owned, is_system False) resolves on the break-glass lookup. The
    # guard must refuse it: the login answers the documented 503 with the
    # missing-user warning, not the ambiguous one, and never authenticates
    # the person-owned row through the device PIN.
    monkeypatch.setattr(time, "time", lambda: TEST_WINDOW * 60 + 1)
    assert device_pin_matches(TEST_PIN) is True

    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        db.add(
            User(
                email=RECOVERY_SYSTEM_USER_EMAIL,
                first_name="Former",
                last_name="Owner",
                pin_hash=auth.hash_pin("4321"),
                role_id=operator_role_id,
                is_active=True,
                is_system=False,
            )
        )
        await db.commit()

    try:
        with caplog.at_level(
            logging.WARNING, logger="openshelf_os_server.routers.auth"
        ):
            response = await unauthenticated_client.post(
                "/api/auth/login/json",
                json={"identifier": "admin@opshelf.com", "pin": TEST_PIN},
            )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "recovery_user_missing"
        missing = [
            record
            for record in caplog.records
            if record.getMessage() == "recovery_user_missing_on_device_pin_login"
        ]
        assert len(missing) == 1
        # The ambiguous warning claims two rows exist; this shape has one.
        ambiguous = [
            record
            for record in caplog.records
            if record.getMessage() == "recovery_user_ambiguous_on_device_pin_login"
        ]
        assert ambiguous == []
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.asyncio
async def test_login_with_duplicate_email_rows_signs_in_as_the_oldest_row(
    unauthenticated_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Sign-in matches emails case-insensitively while the stored unique index was
    # case-sensitive, so a field database can hold two active rows that one typed
    # address matches. The login must resolve the oldest row instead of answering
    # 500 db_error, and warn once with both ids and no credential value.
    # Point DEVICE_PIN_KEY at a missing file (the file's missing-key convention)
    # so device PINs stay disabled: the younger row's 401 leg then cannot depend
    # on the host's ambient key minting newest_pin for the current window.
    monkeypatch.setenv("DEVICE_PIN_KEY", str(tmp_path / "missing-key"))
    shared_email = "shared@opshelf.com"
    variant_email = "Shared@opshelf.com"
    oldest_pin, newest_pin = "1357", "2468"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    ids: list[int] = []
    async with AsyncSessionLocal() as db:
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        for email, pin in ((variant_email, oldest_pin), (shared_email, newest_pin)):
            row = User(
                email=email,
                first_name="Shared",
                last_name="Owner",
                pin_hash=auth.hash_pin(pin),
                role_id=operator_role_id,
                is_active=True,
                is_system=False,
            )
            db.add(row)
            await db.flush()
            ids.append(int(row.id))
        await db.commit()
    oldest_id, newest_id = ids

    try:
        with caplog.at_level(logging.WARNING, logger="openshelf_os_server.core.login"):
            response = await unauthenticated_client.post(
                "/api/auth/login/json",
                json={"identifier": shared_email, "pin": oldest_pin},
            )
        assert response.status_code == 200
        me = await unauthenticated_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {response.json()['access_token']}"},
        )
        assert me.status_code == 200
        assert me.json()["id"] == oldest_id

        duplicates = [
            record
            for record in caplog.records
            if record.getMessage() == "duplicate_identifier_rows"
        ]
        assert len(duplicates) == 1
        assert duplicates[0].branch == "email"
        assert duplicates[0].user_ids == [oldest_id, newest_id]
        assert duplicates[0].count == 2
        # A login identifier is a credential: only ids and the count are logged.
        # caplog.text renders only the event name (pytest.ini sets no log_format),
        # so absence is checked over each record's dict, where structlog kwargs land.
        assert all(
            value not in f"{record.__dict__}"
            for record in caplog.records
            for value in (shared_email, variant_email)
        )

        # The younger duplicate is never tried: its own PIN is a failed login.
        younger = await unauthenticated_client.post(
            "/api/auth/login/json",
            json={"identifier": shared_email, "pin": newest_pin},
        )
        assert younger.status_code == 401
        assert younger.json()["detail"]["code"] == "login_failed"
    finally:
        async with AsyncSessionLocal() as db:
            for row_id in ids:
                await db.execute(delete(AuditLog).where(AuditLog.user_id == row_id))
                await db.execute(delete(User).where(User.id == row_id))
            await db.commit()


@pytest.mark.asyncio
async def test_login_with_a_duplicated_login_barcode_signs_in_as_the_oldest_row(
    unauthenticated_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A barcode assigned before login_barcode got its unique index can sit on two
    # active person rows, and the barcode branch matches it exactly. Same contract
    # as the email branch: oldest row wins, one warning, no crash. The index has to
    # come off for the duration because the test schema enforces uniqueness.
    barcode = "USR-123456789012345678901234"
    oldest_pin, newest_pin = "1357", "2468"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    ids: list[int] = []
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("DROP INDEX ix_users_login_barcode"))
            operator_role_id = (
                await db.execute(select(Role.id).where(Role.name == "operator"))
            ).scalar_one()
            for email, pin in (
                ("oldest-barcode@opshelf.com", oldest_pin),
                ("younger-barcode@opshelf.com", newest_pin),
            ):
                row = User(
                    email=email,
                    first_name="Shared",
                    last_name="Barcode",
                    pin_hash=auth.hash_pin(pin),
                    login_barcode=barcode,
                    role_id=operator_role_id,
                    is_active=True,
                    is_system=False,
                )
                db.add(row)
                await db.flush()
                ids.append(int(row.id))
            await db.commit()
        assert ids[0] < ids[1]

        with caplog.at_level(logging.WARNING, logger="openshelf_os_server.core.login"):
            response = await unauthenticated_client.post(
                "/api/auth/login/json",
                json={"identifier": barcode, "pin": oldest_pin},
            )
        assert response.status_code == 200
        me = await unauthenticated_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {response.json()['access_token']}"},
        )
        assert me.status_code == 200
        assert me.json()["id"] == ids[0]

        duplicates = [
            record
            for record in caplog.records
            if record.getMessage() == "duplicate_identifier_rows"
        ]
        assert len(duplicates) == 1
        assert duplicates[0].branch == "barcode"
        assert duplicates[0].user_ids == ids
        assert duplicates[0].count == 2
        # The scanned barcode is a credential: it never reaches the log line.
        assert all(barcode not in f"{record.__dict__}" for record in caplog.records)
    finally:
        async with AsyncSessionLocal() as db:
            for row_id in ids:
                await db.execute(delete(AuditLog).where(AuditLog.user_id == row_id))
                await db.execute(delete(User).where(User.id == row_id))
            await db.execute(
                text(
                    "CREATE UNIQUE INDEX ix_users_login_barcode ON users (login_barcode)"
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_relay_identity_selection_excludes_the_recovery_account(
    seeded_db: AsyncGenerator[None, None],
) -> None:
    # The recovery account holds an active is_system admin row too, and the relay
    # identity query picks the lowest-id match. Once the developer row is deleted
    # and recreated (its new id above the recovery row's), the old selection
    # silently authenticated relay service tokens as the break-glass account.
    # Selection must exclude the recovery row by email and keep the no-match
    # contract when no other candidate is left.
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)
    async with AsyncSessionLocal() as db:
        admin_role = (
            await db.execute(select(Role).filter(Role.name == "admin"))
        ).scalar_one()
        # Start from no candidate rows so the seeded order is the only order;
        # audit rows referencing a user must go first (users.id is an FK).
        for email in (DEVELOPER_SYSTEM_USER_EMAIL, RECOVERY_SYSTEM_USER_EMAIL):
            row_id = (
                await db.execute(select(User.id).where(User.email == email))
            ).scalar_one_or_none()
            if row_id is not None:
                await db.execute(delete(AuditLog).where(AuditLog.user_id == row_id))
                await db.execute(delete(User).where(User.id == row_id))
        await db.commit()

        recovery = User(
            email=RECOVERY_SYSTEM_USER_EMAIL,
            first_name="Recovery",
            last_name="Account",
            pin_hash=auth.hash_pin("0000"),
            role_id=admin_role.id,
            is_active=True,
            is_system=True,
        )
        db.add(recovery)
        await db.commit()
        developer = User(
            email=DEVELOPER_SYSTEM_USER_EMAIL,
            first_name="Developer",
            last_name="System",
            pin_hash=auth.hash_pin("1111"),
            role_id=admin_role.id,
            is_active=True,
            is_system=True,
        )
        db.add(developer)
        await db.commit()
        assert developer.id > recovery.id  # the recreated-developer scenario

        selected = await auth_deps._get_relay_system_user(db)
        assert selected.id == developer.id
        assert selected.email == DEVELOPER_SYSTEM_USER_EMAIL

        # With the developer row absent no candidate remains: the existing
        # no-match contract is 503 relay_identity_unavailable, never the
        # recovery account. Restore a usable developer row for later tests.
        await db.execute(delete(User).where(User.id == developer.id))
        await db.commit()
        with pytest.raises(HTTPException) as excinfo:
            await auth_deps._get_relay_system_user(db)
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail["code"] == "relay_identity_unavailable"

        db.add(
            User(
                email=DEVELOPER_SYSTEM_USER_EMAIL,
                first_name="Developer",
                last_name="System",
                pin_hash=auth.hash_pin("1111"),
                role_id=admin_role.id,
                is_active=True,
                is_system=True,
            )
        )
        await db.commit()


async def test_resolve_login_barcode_with_duplicate_rows_returns_oldest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The scan-token path resolves barcodes without going through resolve_identifier;
    # a legacy duplicate barcode must not 500 the kiosk scan. Same contract as the
    # identifier login: oldest row wins, one warning, ids only, index restored.
    barcode = "USR-987654321098765432109876"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)
    ids: list[int] = []
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("DROP INDEX ix_users_login_barcode"))
            operator_role_id = (
                await db.execute(select(Role.id).where(Role.name == "operator"))
            ).scalar_one()
            for email in ("scan-oldest@opshelf.com", "scan-younger@opshelf.com"):
                row = User(
                    email=email,
                    first_name="Scan",
                    last_name="Duplicate",
                    pin_hash=auth.hash_pin("1111"),
                    login_barcode=barcode,
                    role_id=operator_role_id,
                    is_active=True,
                    is_system=False,
                )
                db.add(row)
                await db.flush()
                ids.append(int(row.id))
            await db.commit()
        assert ids[0] < ids[1]

        with caplog.at_level(logging.WARNING, logger="openshelf_os_server.core.login"):
            async with AsyncSessionLocal() as db:
                user = await resolve_login_barcode(db, barcode)

        assert user is not None
        assert user.id == ids[0]
        duplicates = [
            record
            for record in caplog.records
            if record.getMessage() == "duplicate_identifier_rows"
        ]
        assert len(duplicates) == 1
        assert duplicates[0].branch == "barcode_scan"
        assert duplicates[0].user_ids == ids
        assert duplicates[0].count == 2
        # The scanned barcode is a credential: it never reaches the log line.
        assert all(barcode not in f"{record.__dict__}" for record in caplog.records)
    finally:
        async with AsyncSessionLocal() as db:
            for row_id in ids:
                await db.execute(delete(AuditLog).where(AuditLog.user_id == row_id))
                await db.execute(delete(User).where(User.id == row_id))
            await db.execute(
                text(
                    "CREATE UNIQUE INDEX ix_users_login_barcode ON users (login_barcode)"
                )
            )
            await db.commit()

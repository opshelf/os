from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from openshelf_os_server.core.auth import AuthService
from openshelf_os_server.database.models import User
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.main import _ensure_developer_user
from openshelf_os_server.settings import DEVELOPER_SYSTEM_USER_EMAIL, get_settings


@pytest.fixture
def dev_mode_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    auth = get_settings().auth
    monkeypatch.setattr(auth, "dev_mode", True)
    monkeypatch.setattr(auth, "require_auth", False)
    monkeypatch.setattr(auth, "dev_auto_user", DEVELOPER_SYSTEM_USER_EMAIL)


async def _admin_token(expires_minutes: int) -> str:
    async with AsyncSessionLocal() as db:
        admin = (await db.execute(select(User).filter(User.email == "admin@opshelf.com"))).scalar_one()
    settings = get_settings()
    return AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm).create_access_token(
        user_id=admin.id,
        email=admin.email,
        role="admin",
        permissions=[],
        expires_minutes=expires_minutes,
    )


@pytest.mark.asyncio
async def test_dev_mode_falls_back_to_developer_only_without_a_token(
    unauthenticated_client: httpx.AsyncClient, dev_mode_auth: None
) -> None:
    await _ensure_developer_user()

    anonymous = await unauthenticated_client.get("/api/auth/me")
    assert anonymous.status_code == 200
    assert anonymous.json()["email"] == DEVELOPER_SYSTEM_USER_EMAIL

    # An expired session must reach the kiosk as 401 (refresh or lock screen), not
    # silently continue as the developer system user.
    for token in (await _admin_token(-1), "not-a-jwt"):
        response = await unauthenticated_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401

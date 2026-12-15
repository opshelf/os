"""Developer UI enablement gate and /api/system/info advertisement.

Production, demo, and mock devices keep dev_ui disabled unless DEVELOPER_UI_ENABLED
is set to a truthy value; development mode always enables it.
"""
from httpx import ASGITransport, AsyncClient
import pytest

from openshelf_os.operating_mode import (
    DEVELOPER_UI_ENABLED_ENV,
    OperatingMode,
    is_developer_ui_enabled,
)
from openshelf_os_server import main


@pytest.mark.parametrize("raw", [None, "", "0", "false", "no", "off"])
def test_non_development_modes_disable_developer_ui_when_unset_or_falsey(
    monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    if raw is None:
        monkeypatch.delenv(DEVELOPER_UI_ENABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(DEVELOPER_UI_ENABLED_ENV, raw)

    assert is_developer_ui_enabled(OperatingMode.production) is False
    assert is_developer_ui_enabled(OperatingMode.demo) is False
    assert is_developer_ui_enabled(OperatingMode.mock) is False
    assert is_developer_ui_enabled(OperatingMode.development) is True


def test_non_development_modes_enable_developer_ui_when_env_is_truthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DEVELOPER_UI_ENABLED_ENV, "1")

    assert is_developer_ui_enabled(OperatingMode.production) is True
    assert is_developer_ui_enabled(OperatingMode.demo) is True
    assert is_developer_ui_enabled(OperatingMode.mock) is True


async def test_system_info_reports_developer_ui_enabled_without_authentication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "get_operating_mode", lambda: OperatingMode.production)
    monkeypatch.delenv(DEVELOPER_UI_ENABLED_ENV, raising=False)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        locked = await client.get("/api/system/info")
        assert locked.status_code == 200
        assert locked.json()["developer_ui_enabled"] is False

        monkeypatch.setenv(DEVELOPER_UI_ENABLED_ENV, "1")
        enabled = await client.get("/api/system/info")
        assert enabled.status_code == 200
        assert enabled.json()["developer_ui_enabled"] is True

        monkeypatch.setenv(DEVELOPER_UI_ENABLED_ENV, "false")
        disabled = await client.get("/api/system/info")
        assert disabled.status_code == 200
        assert disabled.json()["developer_ui_enabled"] is False

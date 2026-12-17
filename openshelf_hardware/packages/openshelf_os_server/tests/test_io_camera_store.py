"""Pictures taken on a store: never outside their folder, and never in the way of the store."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from openshelf_os.iobox.iobox_localizer.models import UvcCamConfig
from openshelf_os_server.core.io_camera import io_camera, io_camera_store
from openshelf_os_server.routers import robot as robot_router


@pytest.mark.parametrize("name", ["../../base", "/etc/passwd", "..", "a/../../b", "C:\\x", "dev_ui", "", "药" * 300])
def test_an_item_name_never_leads_outside_its_own_folder(name, tmp_path) -> None:
    folder = io_camera.item_folder_name(name, None)

    path = (tmp_path / folder).resolve()
    path.mkdir()
    assert path.parent == tmp_path.resolve()
    assert folder != io_camera.DEV_UI_FOLDER


async def test_a_failing_camera_never_fails_the_store(monkeypatch) -> None:
    def broken():
        raise RuntimeError("camera gone")

    monkeypatch.setattr(io_camera_store, "_calibrated_camera", lambda: object())
    monkeypatch.setattr(io_camera_store, "capture_frames", broken)
    worker = SimpleNamespace(
        is_busy=lambda: False, is_io_door_open=lambda: False, is_light_curtain_blocked=lambda: False
    )

    await io_camera_store.capture_store_item(
        worker=worker,
        barcode="1",
        item_name="bottle",
        user_id=1,
        request_correlation_id=None,
        human_dimensions=None,
        human_dimensions_source=None,
    )


@pytest.mark.parametrize("enabled", [True, False])
async def test_an_uncalibrated_camera_blocks_stores_only_when_localization_is_on(monkeypatch, enabled) -> None:
    camera = UvcCamConfig(enabled=enabled)
    config = SimpleNamespace(robot=SimpleNamespace(io=SimpleNamespace(usb_camera=camera)))
    monkeypatch.setattr(io_camera_store, "get_root_config", lambda: config)
    # The first step after the check; reaching it means the store was not blocked.
    monkeypatch.setattr(robot_router, "_parse_requested_store_location", lambda _item: 1 / 0)
    command = robot_router.StoreItemCommand(item={"barcode": "1"}, request_id="r")

    with pytest.raises(HTTPException if enabled else ZeroDivisionError) as stopped:
        await robot_router._prepare_store_command(command, None, None, None)

    if enabled:
        assert stopped.value.detail["code"] == "io_camera_not_calibrated"

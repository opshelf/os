"""The IO box camera: opening it, its live feed, taking pictures, and where those are kept.

This owns the camera, with the settings in ``robot.io.usb_camera``. Only one part of the API
can hold the device, so anything else that needs frames takes the camera from here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

import cv2
import numpy as np
from hardware.uvc_camera import UvcCamera
from openshelf_os.runtime_state import RuntimeStatePaths
from openshelf_os_server.core.camera import register_camera, unregister_camera_manager
from openshelf_os_server.settings import get_root_config

logger = logging.getLogger(__name__)

# The camera's id in the camera list and in its live feed's path.
CAMERA_ID = "io_box"

CAPTURE_FRAMES = 5
# Spreads the frames over half a second, so a change in lighting or exposure shows up.
CAPTURE_INTERVAL_S = 0.1

DEV_UI_FOLDER = "dev_ui"
MAX_FOLDER_NAME_LENGTH = 80


class IOCamera:
    """The one open handle on the IO box camera; use the shared ``io_box_camera``."""

    def __init__(self) -> None:
        self._camera: UvcCamera | None = None
        # True once something asked for the camera, whether or not it opened.
        self._requested = False
        self._lock = asyncio.Lock()

    @property
    def is_requested(self) -> bool:
        """Whether the camera should be open on this machine."""
        return self._requested

    @property
    def is_open(self) -> bool:
        """Whether the camera is open."""
        return self._camera is not None

    @property
    def device(self) -> UvcCamera:
        """The open camera. Raises ``RuntimeError`` when it is off or could not be opened."""
        if self._camera is None:
            raise RuntimeError("the IO box camera is not open")
        return self._camera

    async def start_if_enabled(self) -> None:
        """Open the camera if ``robot.io.usb_camera.enabled`` is set. Raises when it cannot be opened."""
        if get_root_config().robot.io.usb_camera.enabled is True:
            await self.start()

    async def start(self) -> UvcCamera:
        """Open the camera, or return it if it is open already. Raises when it cannot be opened."""
        async with self._lock:
            self._requested = True
            if self._camera is not None:
                return self._camera
            config = get_root_config().robot.io.usb_camera
            params = config.camera_params
            camera = UvcCamera(
                device=config.device,
                width=params.width,
                height=params.height,
                fps=params.fps,
                flip_horizontal=params.flip_horizontal,
                buffer_size=params.buffer_size,
                exposure_100us=params.exposure_100us,
            )
            await asyncio.to_thread(camera.start)
            register_camera(CAMERA_ID, camera, "IOBoxCamera")
            self._camera = camera
            return camera

    async def stop(self) -> None:
        """Close the camera and end its live feed."""
        async with self._lock:
            camera, self._camera, self._requested = self._camera, None, False
            if camera is None:
                return
            await unregister_camera_manager(CAMERA_ID)
            await asyncio.to_thread(camera.stop)


io_box_camera = IOCamera()


# ---------------------------------------------------------------------- #
#  Pictures
# ---------------------------------------------------------------------- #


def empty_box_path() -> Path:
    """Where the calibration keeps its picture of the empty box. Part of the calibration, so not overwritten here."""
    return RuntimeStatePaths.current().calibration_dir / "io_camera" / "empty_box.png"


def captured_images_dir() -> Path:
    return RuntimeStatePaths.current().data_dir / "captured-images"


def item_folder_name(item_name: str | None, barcode: str | None) -> str:
    """Return the folder name for an item: its name, with anything unsafe in a path replaced.

    Names are arbitrary text, so this must never give a path outside the images folder.
    """
    for text in (item_name, barcode):
        name = re.sub(r"[^\w\- ]+", "_", text or "")[:MAX_FOLDER_NAME_LENGTH].strip(" _")
        # Accented and Chinese letters take several bytes each, and a file name may have 255.
        name = name.encode()[:200].decode(errors="ignore")
        if name != "":
            return f"{name}_item" if name.lower() == DEV_UI_FOLDER else name
    return "unnamed_item"


def capture_frames() -> list[np.ndarray]:
    """Take a few frames of the IO box. Blocks for about 0.6 s; raises when the camera is unavailable."""
    camera = io_box_camera.device
    # With no stream running, the first read can be a frame buffered a while ago.
    camera.capture_raw()
    frames: list[np.ndarray] = []
    for _ in range(CAPTURE_FRAMES):
        time.sleep(CAPTURE_INTERVAL_S)
        frames.append(camera.capture_raw())
    return frames


def write_png(path: Path, image: np.ndarray) -> None:
    """Write ``image`` in one step, so a failed write leaves the file that was there. Raises ``OSError``."""
    success, buffer = cv2.imencode(".png", image)
    if success is False:
        raise OSError(f"could not encode {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_bytes(buffer.tobytes())
    os.replace(partial, path)


def save_captured_images(folder: str, images: dict[str, np.ndarray | None]) -> list[str]:
    """Save ``images`` in a folder of the captured images, over the ones from the last capture.

    An image given as None is deleted, so none is left over from an earlier capture. Returns
    the saved paths, relative to the captured images. A failed write only loses the copies.
    """
    root = captured_images_dir()
    saved: list[str] = []
    try:
        for name, image in images.items():
            path = root / folder / f"{name}.png"
            if image is None:
                path.unlink(missing_ok=True)
                continue
            write_png(path, image)
            saved.append(str(path.relative_to(root)))
    except (OSError, cv2.error) as exc:
        logger.warning("IO camera pictures were not saved", exc_info=exc)
    return saved

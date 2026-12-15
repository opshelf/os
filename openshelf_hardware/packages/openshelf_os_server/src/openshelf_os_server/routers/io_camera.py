from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from uuid import uuid4

import cv2
import numpy as np
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field

from openshelf_os.config.root import RootConfig
from openshelf_os.iobox.iobox_localizer.io_cam_calibration import calibrate
from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig
from openshelf_os_server.core.iobox_sizer import get_iobox_sizer_or_error
from openshelf_os_server.documentation import response_docs
from openshelf_os_server.errors import CODE_MESSAGES, api_error
from openshelf_os_server.settings import get_root_config, update_root_config
from .auth_deps import get_current_user, require_permissions

router = APIRouter(tags=["io-camera"])
logger = logging.getLogger(__name__)

CALIBRATION_FAILED_CODE = "io_camera_calibration_failed"


@dataclass(frozen=True)
class PendingCalibration:
    """The last successful capture, held until it is confirmed or replaced by a new capture."""

    capture_id: str
    measured: CalibrationConfig.Measured


_pending: PendingCalibration | None = None


class CaptureResponse(BaseModel):
    capture_id: str | None = Field(description="Pass to confirm; null when calibration failed.")
    image_base64: str = Field(description="JPEG of the captured frame with the detected features drawn on it.")
    measured: CalibrationConfig.Measured | None = Field(description="Values found; null when calibration failed.")
    error: str | None = Field(default=None, description="What went wrong when calibration failed.")
    error_code: str | None = None


class ConfirmRequest(BaseModel):
    capture_id: str = Field(min_length=1)


class ConfirmResponse(BaseModel):
    success: bool
    calibration_config: CalibrationConfig


def _capture_frame() -> np.ndarray:
    service = get_iobox_sizer_or_error()
    # With no stream running, the first read can be a frame buffered a while ago.
    service.capture_frame()
    return service.capture_frame()


def _encode_jpeg(image: np.ndarray) -> str:
    success, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if success is False:
        raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "frame_encode_failed")
    return base64.b64encode(buffer.tobytes()).decode("ascii")


@router.post(
    "/calibration/capture",
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Capture an IO camera calibration image",
    responses=response_docs(model=CaptureResponse, errors=(401, 403, 500, 503)),
)
async def capture_endpoint() -> CaptureResponse:
    """Capture an IO camera calibration image.

    Requires `robot:control`. Takes one frame of the empty IO box, finds the baseplate and
    its four screws, and returns the annotated image with the measured pixel values. Saves
    nothing: confirm the returned `capture_id` to save. When the features are not found,
    `measured` is null and `error` says what to check. An unavailable camera returns `503`.
    """
    global _pending
    _pending = None
    # calibrate() writes into the config it is given; only confirming may change the real one.
    config = get_root_config().robot.io.usb_camera.model_copy(deep=True)
    try:
        frame = await asyncio.to_thread(_capture_frame)
    except Exception as exc:
        logger.warning("IO camera calibration capture failed", exc_info=exc)
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "camera_unavailable") from exc

    result = await asyncio.to_thread(calibrate, frame, config)
    image = _encode_jpeg(result.annotated)
    if result.measured is None:
        logger.info("IO camera calibration found no result: %s", result.failure)
        return CaptureResponse(
            capture_id=None,
            image_base64=image,
            measured=None,
            error=CODE_MESSAGES[CALIBRATION_FAILED_CODE],
            error_code=CALIBRATION_FAILED_CODE,
        )

    _pending = PendingCalibration(capture_id=uuid4().hex, measured=result.measured)
    return CaptureResponse(capture_id=_pending.capture_id, image_base64=image, measured=result.measured)


@router.post(
    "/calibration/confirm",
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Save the captured IO camera calibration",
    responses=response_docs(model=ConfirmResponse, errors=(401, 403, 409)),
)
async def confirm_endpoint(request: ConfirmRequest) -> ConfirmResponse:
    """Save the captured IO camera calibration.

    Requires `robot:control`. Writes the values measured by the given capture to
    `robot.io.usb_camera.calibration_config` and marks the camera calibrated. Returns `409`
    when that capture was replaced by a newer one, already saved, or lost in a restart.
    """
    global _pending
    pending = _pending
    if pending is None or pending.capture_id != request.capture_id:
        raise api_error(status.HTTP_409_CONFLICT, "io_camera_capture_expired")

    def save(draft: RootConfig) -> None:
        calibration = draft.robot.io.usb_camera.calibration_config
        calibration.measured = pending.measured
        calibration.set_calibrated()

    config = update_root_config(save)
    _pending = None
    logger.info("IO camera calibration saved")
    return ConfirmResponse(success=True, calibration_config=config.robot.io.usb_camera.calibration_config)

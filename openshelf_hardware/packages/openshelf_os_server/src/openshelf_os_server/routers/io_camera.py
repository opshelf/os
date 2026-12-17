from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

import cv2
import numpy as np
from fastapi import APIRouter, Depends, Response, status
from openshelf_os.config.root import RootConfig
from openshelf_os.iobox.iobox_localizer.geometry import Coordinate, DetectedShape
from openshelf_os.iobox.iobox_localizer.image_alignment import (
    AlignmentImages,
    annotate_detection,
    compare_to_calibration,
    find_shape,
    measure_shape,
)
from openshelf_os.iobox.iobox_localizer.io_cam_calibration import calibrate_frames
from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig, UvcCamConfig
from openshelf_os.iobox.iobox_localizer.store_detection import average_frames
from pydantic import BaseModel, Field

from openshelf_os_server.core.io_camera.io_camera import (
    DEV_UI_FOLDER,
    capture_frames,
    empty_box_path,
    io_box_camera,
    save_captured_images,
    write_png,
)
from openshelf_os_server.documentation import response_docs, stream_docs
from openshelf_os_server.errors import CODE_MESSAGES, api_error
from openshelf_os_server.settings import get_root_config, update_root_config

from .auth_deps import get_current_user, require_permissions

router = APIRouter(tags=["io-camera"])
logger = logging.getLogger(__name__)

CALIBRATION_FAILED_CODE = "io_camera_calibration_failed"
CALIBRATION_UNSTABLE_CODE = "io_camera_calibration_unstable"

ITEM_NOT_FOUND_CODE = "io_camera_item_not_found"


@dataclass(frozen=True)
class PendingCalibration:
    """The last successful capture, held until it is confirmed or replaced by a new capture."""

    capture_id: str
    measured: CalibrationConfig.Measured
    # The average of the frames it was measured in: the empty box that items are later compared with.
    empty_box: np.ndarray


_pending: PendingCalibration | None = None


class StatusResponse(BaseModel):
    enabled: bool = Field(description="Whether this machine is set to use the IO box camera.")
    available: bool = Field(description="Whether the camera is open.")


class CaptureResponse(BaseModel):
    capture_id: str | None = Field(description="Pass to confirm; null when calibration failed.")
    image_base64: str = Field(description="JPEG of a captured frame with the detected features drawn on it.")
    measured: CalibrationConfig.Measured | None = Field(description="Values found; null when calibration failed.")
    error: str | None = Field(default=None, description="What went wrong when calibration failed.")
    error_code: str | None = None


class ConfirmRequest(BaseModel):
    capture_id: str = Field(min_length=1)


class ConfirmResponse(BaseModel):
    success: bool
    calibration_config: CalibrationConfig


class Detection(BaseModel):
    kind: Literal["circle", "rectangle", "square"] = Field(
        description="Shape found; a square is a square body around a round cap."
    )
    width_mm: float = Field(description="Bounding box side running left to right; the diameter for a circle.")
    length_mm: float = Field(description="Bounding box side running front to back; the diameter for a circle.")
    centroid_px: Coordinate
    centerline_delta_mm: float = Field(
        description="Left-right distance from the baseplate centerline to the centroid; positive when right of it."
    )
    total_x_width_mm: float = Field(
        description="Left-right distance between the item's leftmost and rightmost points; the diameter for a circle."
    )
    top_to_baseplate_bottom_mm: float = Field(
        description="Distance from the item's point nearest the top of the image to the baseplate's bottom side."
    )


class DetectionResponse(BaseModel):
    image_base64: str = Field(description="JPEG of the captured frame with the detected item labeled on it.")
    detection: Detection | None = Field(description="The item found; null when there was none.")
    error: str | None = Field(default=None, description="What to check when no item was found.")
    error_code: str | None = None


def _jpeg_bytes(image: np.ndarray) -> bytes:
    success, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if success is False:
        raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "frame_encode_failed")
    return buffer.tobytes()


def _encode_jpeg(image: np.ndarray) -> str:
    return base64.b64encode(_jpeg_bytes(image)).decode("ascii")


@router.get(
    "/status",
    dependencies=[Depends(get_current_user)],
    summary="Read IO camera status",
    responses=response_docs(model=StatusResponse, errors=(401,)),
)
async def status_endpoint() -> StatusResponse:
    """Read IO camera status.

    Reports whether the IO box camera is used on this machine and whether it is open.
    Requires authentication.
    """
    return StatusResponse(enabled=io_box_camera.is_requested, available=io_box_camera.is_open)


@router.get(
    "/frame.jpg",
    dependencies=[Depends(get_current_user)],
    summary="Read an IO camera JPEG frame",
    responses=response_docs(
        errors=(401, 500, 503), existing=stream_docs("image/jpeg", "JPEG camera frame bytes.", None)
    ),
    response_class=Response,
)
async def frame_endpoint() -> Response:
    """Read an IO camera JPEG frame.

    Captures one frame and returns JPEG bytes. An unavailable camera returns `503`;
    encoding failure returns `500`.
    """
    try:
        frame = await asyncio.to_thread(io_box_camera.device.capture_raw)
    except Exception as exc:
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "camera_unavailable") from exc
    return Response(content=_jpeg_bytes(frame), media_type="image/jpeg")


@router.post(
    "/calibration/capture",
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Capture an IO camera calibration image",
    responses=response_docs(model=CaptureResponse, errors=(401, 403, 500, 503)),
)
async def capture_endpoint() -> CaptureResponse:
    """Capture an IO camera calibration image.

    Requires `robot:control`. Takes a few frames of the empty IO box, finds the baseplate and
    its four screws in each, and returns an annotated image with the median pixel values. The
    configuration is not changed: confirm the returned `capture_id` to save. When the features
    are not found, or the frames disagree, `measured` is null and `error` says what to check.
    The raw frames of the last capture are kept on the device for troubleshooting. An
    unavailable camera returns `503`.
    """
    global _pending
    _pending = None
    # calibrate_frames() writes into the config it is given; only confirming may change the real one.
    config = get_root_config().robot.io.usb_camera.model_copy(deep=True)
    try:
        frames = await asyncio.to_thread(capture_frames)
    except Exception as exc:
        logger.warning("IO camera calibration capture failed", exc_info=exc)
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "camera_unavailable") from exc

    await asyncio.to_thread(
        save_captured_images, DEV_UI_FOLDER, {f"raw_frame_{index}": frame for index, frame in enumerate(frames, start=1)}
    )
    result = await asyncio.to_thread(calibrate_frames, frames, config)
    image = _encode_jpeg(result.annotated)
    if result.measured is None:
        logger.info("IO camera calibration found no result: %s", result.failure)
        code = CALIBRATION_UNSTABLE_CODE if result.inconsistent is True else CALIBRATION_FAILED_CODE
        return CaptureResponse(
            capture_id=None,
            image_base64=image,
            measured=None,
            error=CODE_MESSAGES[code],
            error_code=code,
        )

    _pending = PendingCalibration(capture_id=uuid4().hex, measured=result.measured, empty_box=average_frames(frames))
    return CaptureResponse(capture_id=_pending.capture_id, image_base64=image, measured=result.measured)


@router.post(
    "/calibration/confirm",
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Save the captured IO camera calibration",
    responses=response_docs(model=ConfirmResponse, errors=(401, 403, 409, 500)),
)
async def confirm_endpoint(request: ConfirmRequest) -> ConfirmResponse:
    """Save the captured IO camera calibration.

    Requires `robot:control`. Writes the values measured by the given capture to
    `robot.io.usb_camera.calibration_config`, marks the camera calibrated, and keeps the
    captured image as the empty IO box that item detection compares with. Returns `409`
    when that capture was replaced by a newer one, already saved, or lost in a restart.
    """
    global _pending
    pending = _pending
    if pending is None or pending.capture_id != request.capture_id:
        raise api_error(status.HTTP_409_CONFLICT, "io_camera_capture_expired")

    # First, so a calibration is never saved without the image detection needs.
    try:
        await asyncio.to_thread(write_png, empty_box_path(), pending.empty_box)
    except OSError as exc:
        raise api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, "io_camera_reference_save_failed") from exc

    def save(draft: RootConfig) -> None:
        calibration = draft.robot.io.usb_camera.calibration_config
        calibration.measured = pending.measured
        calibration.set_calibrated()

    config = update_root_config(save)
    _pending = None
    logger.info("IO camera calibration saved")
    return ConfirmResponse(success=True, calibration_config=config.robot.io.usb_camera.calibration_config)


def _detect(frame: np.ndarray, empty_box: np.ndarray, config: UvcCamConfig) -> tuple[AlignmentImages, DetectedShape | None]:
    images = compare_to_calibration(frame, empty_box, config)
    return images, find_shape(images, config)


@router.post(
    "/detection/capture",
    dependencies=[Depends(get_current_user), Depends(require_permissions("robot:control"))],
    summary="Detect an item in the IO box",
    responses=response_docs(model=DetectionResponse, errors=(401, 403, 409, 500, 503)),
)
async def detect_endpoint() -> DetectionResponse:
    """Detect an item in the IO box.

    Requires `robot:control`. Averages a few frames, compares the result with the empty IO box image kept
    by the last calibration, and returns the labeled image with the item's size and position.
    Sizes are at the scale of the baseplate, so a tall item measures larger than it is. Saves
    no result. When no item is found, `detection` is null and `error` says what to check.
    Returns `409` when the camera is not calibrated, the empty-box image is missing, or the
    two images cannot be compared. An unavailable camera returns `503`.
    """
    config = get_root_config().robot.io.usb_camera
    if config.calibration_config.calibrated is False:
        raise api_error(status.HTTP_409_CONFLICT, "io_camera_not_calibrated")

    empty_box = await asyncio.to_thread(cv2.imread, str(empty_box_path()), cv2.IMREAD_COLOR)
    if empty_box is None:
        raise api_error(status.HTTP_409_CONFLICT, "io_camera_reference_missing")

    try:
        frame = average_frames(await asyncio.to_thread(capture_frames))
    except Exception as exc:
        logger.warning("IO camera detection capture failed", exc_info=exc)
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "camera_unavailable") from exc

    await asyncio.to_thread(save_captured_images, DEV_UI_FOLDER, {"raw_detection_frame": frame})
    try:
        images, shape = await asyncio.to_thread(_detect, frame, empty_box, config)
    except ValueError as exc:
        raise api_error(status.HTTP_409_CONFLICT, "io_camera_detection_failed") from exc

    image = _encode_jpeg(annotate_detection(images, shape, config))
    if shape is None:
        return DetectionResponse(
            image_base64=image,
            detection=None,
            error=CODE_MESSAGES[ITEM_NOT_FOUND_CODE],
            error_code=ITEM_NOT_FOUND_CODE,
        )

    found = measure_shape(shape, config)
    return DetectionResponse(
        image_base64=image,
        detection=Detection(
            kind=shape.kind,  # type: ignore[arg-type]
            width_mm=found.width_mm,
            length_mm=found.length_mm,
            centroid_px=found.centroid_px,
            centerline_delta_mm=found.centerline_delta_mm,
            total_x_width_mm=found.total_x_width_mm,
            top_to_baseplate_bottom_mm=found.top_to_baseplate_bottom_mm,
        ),
    )

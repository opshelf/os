"""The item detection logged with each store, from pictures of the IO box.

On a barcode scan the box is usually still empty, so :func:`start_scan_capture` takes a
picture then. If it passes every check, the item stored next is compared with it. On the
store request :func:`capture_store_item` takes the item's picture, and detection runs
against both that scan picture and the one kept by the calibration.

The results are only logged. Nothing here changes, delays by more than the capture, or
fails a store.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig, UvcCamConfig
from openshelf_os.iobox.iobox_localizer.store_detection import (
    EmptyBoxCheck,
    ItemDetection,
    average_frames,
    check_empty_box,
    detect_item,
)
from openshelf_os.iobox.scale_manager import SCALE_OCCUPIED_THRESHOLD_GRAMS
from openshelf_os.robot.worker import RobotWorker
from openshelf_os_server.core.io_camera.io_camera import (
    capture_frames,
    empty_box_path,
    io_box_camera,
    item_folder_name,
    save_captured_images,
)
from openshelf_os_server.database.models import IOCameraDetection, Item
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.settings import get_root_config
from sqlalchemy import select

logger = logging.getLogger(__name__)

# Longest a store waits for the item's picture.
ITEM_CAPTURE_TIMEOUT_S = 2.0
SCALE_READ_TIMEOUT_S = 1.0

ITEM_PICTURE = "item"
SCAN_REFERENCE_PICTURE = "scan_reference"
SCAN_REJECTED_PICTURE = "scan_rejected"


@dataclass(frozen=True)
class ScanPicture:
    """The picture taken on one barcode scan, and why it cannot be used, if it cannot."""

    image: np.ndarray | None
    taken_at: float  # time.monotonic()
    problems: tuple[str, ...]
    check: EmptyBoxCheck | None
    # The calibration it was checked against; a new calibration makes the picture unusable.
    measured: CalibrationConfig.Measured | None


_scan_task: asyncio.Task[ScanPicture] | None = None
_last_good_scan: ScanPicture | None = None
_background_tasks: set[asyncio.Task[Any]] = set()
_vision_pool: ProcessPoolExecutor | None = None


# ---------------------------------------------------------------------- #
#  Separate process for the image work
# ---------------------------------------------------------------------- #


def _init_vision_process() -> None:
    os.nice(10)
    cv2.setNumThreads(1)


async def _run_vision[T](work: Callable[..., T], *args: Any) -> T:
    """Run ``work`` in the image process, one job at a time.

    It takes seconds of CPU while the robot may be moving. In a thread it would hold up this
    process, which also watches the e-stop and the light curtain.
    """
    global _vision_pool
    if _vision_pool is None:
        _vision_pool = ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"), initializer=_init_vision_process
        )
    pool = _vision_pool
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, work, *args)
    except BrokenProcessPool:
        # The process died, for example out of memory. The next job starts a new one.
        if _vision_pool is pool:
            _vision_pool = None
        pool.shutdown(wait=False)
        raise


def _track(task: asyncio.Task[Any]) -> None:
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def stop_store_detection() -> None:
    """Drop unfinished image work and stop its process."""
    global _scan_task, _last_good_scan, _vision_pool
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _scan_task = None
    _last_good_scan = None
    pool, _vision_pool = _vision_pool, None
    if pool is not None:
        # Shutting down only waits for the running job, which would hold up the API's exit.
        processes = list((pool._processes or {}).values())
        pool.shutdown(wait=False, cancel_futures=True)
        for process in processes:
            process.terminate()


# ---------------------------------------------------------------------- #
#  Scan: the reference picture
# ---------------------------------------------------------------------- #


def needs_calibration_before_store() -> bool:
    """Whether stores must wait for a calibration: localization is on, but its camera has none."""
    config = get_root_config().robot.io.usb_camera
    return config.enabled is True and config.calibration_config.calibrated is False


def _calibrated_camera() -> UvcCamConfig | None:
    """The camera's config, or None when pictures are not wanted or could not be compared."""
    config = get_root_config().robot.io.usb_camera
    reason: str | None = None
    if config.enabled is False:
        reason = "disabled"
    elif io_box_camera.is_open is False:
        reason = "camera_unavailable"
    elif config.calibration_config.calibrated is False:
        reason = "not_calibrated"
    if reason is not None:
        logger.info("IO camera picture skipped", extra={"reason": reason})
        return None
    return config.model_copy(deep=True)


async def _io_box_problems(worker: RobotWorker) -> list[str]:
    """Why the IO box may not be empty and still right now, as far as the sensors can tell."""
    problems: list[str] = []
    if worker.is_busy() is True:
        problems.append("robot_busy")
    if worker.is_io_door_open() is not False:
        problems.append("door_not_closed")
    if worker.is_light_curtain_blocked() is True:
        problems.append("curtain_blocked")
    if worker.scale_enabled is False:
        # Only the picture itself could show the box is empty, and that is what is being checked.
        problems.append("no_scale")
        return problems
    try:
        reading = await asyncio.wait_for(worker.get_scale_data(), SCALE_READ_TIMEOUT_S)
    except Exception as exc:
        logger.warning("IO camera scan check could not read the scale", exc_info=exc)
        problems.append("scale_unreadable")
    else:
        if reading.absolute_weight > SCALE_OCCUPIED_THRESHOLD_GRAMS:
            problems.append("scale_occupied")
    return problems


async def _capture_scan(worker: RobotWorker, camera: UvcCamConfig) -> ScanPicture:
    """Take a picture of the box and check it is empty. Never raises: a failure is one of the problems."""
    global _last_good_scan
    taken_at = time.monotonic()
    image: np.ndarray | None = None
    check: EmptyBoxCheck | None = None
    problems: list[str] = []
    try:
        problems += await _io_box_problems(worker)
        frames = await asyncio.to_thread(capture_frames)
        # Again afterwards: the item may have gone in while the frames were taken.
        problems += await _io_box_problems(worker)
        image = await asyncio.to_thread(average_frames, frames)
        calibration = await asyncio.to_thread(cv2.imread, str(empty_box_path()), cv2.IMREAD_COLOR)
        if calibration is None:
            problems.append("calibration_picture_missing")
        else:
            check = await _run_vision(check_empty_box, frames, calibration, camera)
            problems += check.problems
    except Exception as exc:
        logger.warning("IO camera scan picture failed", exc_info=exc)
        problems.append("capture_failed")

    scan = ScanPicture(
        image=image,
        taken_at=taken_at,
        problems=tuple(dict.fromkeys(problems)),
        check=check,
        measured=camera.calibration_config.measured,
    )
    if len(scan.problems) == 0:
        _last_good_scan = scan
    # Never the scanned code: operators also sign in by scanning their badge.
    logger.info(
        "IO camera scan picture %s",
        "accepted" if len(scan.problems) == 0 else "rejected",
        extra={"problems": scan.problems, "check": check.model_dump(mode="json") if check is not None else None},
    )
    return scan


def start_scan_capture(worker: RobotWorker) -> None:
    """Take the reference picture for the next store in the background. Never raises."""
    global _scan_task
    try:
        if _scan_task is not None and _scan_task.done() is False:
            return
        camera = _calibrated_camera()
        if camera is None:
            return
        _scan_task = asyncio.create_task(_capture_scan(worker, camera), name="io-camera-scan")
        _track(_scan_task)
    except Exception as exc:
        logger.warning("IO camera scan picture could not start", exc_info=exc)


# ---------------------------------------------------------------------- #
#  Store: the item picture
# ---------------------------------------------------------------------- #


async def _detect(image: np.ndarray, reference: np.ndarray | None, camera: UvcCamConfig) -> ItemDetection | None:
    if reference is None:
        return None
    try:
        return await _run_vision(detect_item, image, reference, camera)
    except Exception as exc:
        logger.warning("IO camera item detection failed", exc_info=exc)
        return None


async def _save_detection(*, barcode: str | None, **columns: Any) -> None:
    """Add one row to ``io_camera_detections``, linked to the item with ``barcode`` if there is one."""
    async with AsyncSessionLocal() as session:
        item_id = None
        if barcode is not None:
            item_id = (await session.execute(select(Item.id).where(Item.barcode == barcode))).scalar_one_or_none()
        session.add(IOCameraDetection(item_id=item_id, barcode=barcode, **columns))
        await session.commit()


async def _detect_and_record(
    image: np.ndarray,
    camera: UvcCamConfig,
    scan_task: asyncio.Task[ScanPicture] | None,
    conditions: dict[str, Any],
    record: dict[str, Any],
) -> None:
    """Detect the item against both references, then save the pictures and the results."""
    stored_at = time.monotonic()
    try:
        previous = _last_good_scan
        scan = await asyncio.shield(scan_task) if scan_task is not None else None
        accepted = scan is not None and len(scan.problems) == 0
        reference = scan if accepted else previous
        if reference is not None and reference.measured != camera.calibration_config.measured:
            reference = None

        folder = item_folder_name(record["item_name"], record["barcode"])
        pictures = await asyncio.to_thread(
            save_captured_images,
            folder,
            {
                ITEM_PICTURE: image,
                SCAN_REFERENCE_PICTURE: reference.image if reference is not None else None,
                SCAN_REJECTED_PICTURE: scan.image if scan is not None and accepted is False else None,
            },
        )

        calibration = await asyncio.to_thread(cv2.imread, str(empty_box_path()), cv2.IMREAD_COLOR)
        against_scan = await _detect(image, reference.image if reference is not None else None, camera)
        against_calibration = await _detect(image, calibration, camera)

        result = {
            "conditions": conditions,
            "scan": {
                "reference": None if reference is None else "scan" if accepted else "previous_scan",
                "reference_age_s": None if reference is None else round(stored_at - reference.taken_at, 1),
                "problems": list(scan.problems) if scan is not None else ["no_scan"],
                "check": scan.check.model_dump(mode="json") if scan is not None and scan.check is not None else None,
            },
            "against_scan": against_scan.model_dump(mode="json") if against_scan is not None else None,
            "against_calibration": (
                against_calibration.model_dump(mode="json") if against_calibration is not None else None
            ),
            "pictures": pictures,
        }
        logger.info("IO camera store detection", extra={"detection": result})
        best = against_scan or against_calibration
        await _save_detection(**record, detected=best.detected if best is not None else None, result=result)
    except Exception as exc:
        logger.warning("IO camera store detection was not recorded", exc_info=exc)


async def capture_store_item(
    *,
    worker: RobotWorker,
    barcode: str | None,
    item_name: str | None,
    user_id: int | None,
    request_correlation_id: str | None,
    human_dimensions: dict[str, Any] | None,
    human_dimensions_source: str | None,
) -> None:
    """Take the picture of an item about to be stored; detection then runs in the background.

    Returns once the picture is taken, so the robot cannot reach for the item first, or after
    ``ITEM_CAPTURE_TIMEOUT_S``. Never raises.
    """
    global _scan_task
    # Taken even when the picture fails, so a later store cannot use this one's scan.
    scan_task, _scan_task = _scan_task, None
    try:
        camera = _calibrated_camera()
        if camera is None:
            return
        conditions = {
            "robot_busy": worker.is_busy(),
            "door_open": worker.is_io_door_open(),
            "curtain_blocked": worker.is_light_curtain_blocked(),
        }
        frames = await asyncio.wait_for(asyncio.to_thread(capture_frames), ITEM_CAPTURE_TIMEOUT_S)
        image = await asyncio.to_thread(average_frames, frames)
        record = {
            "barcode": barcode,
            "item_name": item_name,
            "user_id": user_id,
            "request_correlation_id": request_correlation_id,
            "manual_dimensions": human_dimensions,
            "manual_dimensions_source": human_dimensions_source,
        }
        _track(
            asyncio.create_task(
                _detect_and_record(image, camera, scan_task, conditions, record), name="io-camera-store-detection"
            )
        )
    except Exception as exc:
        logger.warning("IO camera item picture failed", exc_info=exc)

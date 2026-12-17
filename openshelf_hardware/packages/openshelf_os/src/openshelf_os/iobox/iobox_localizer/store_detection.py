"""The image work behind each store: is the scan picture an empty box, and what item was put in.

Both functions take seconds of CPU on a device, so the API runs them in a separate
process. They take and return plain, picklable values, and read and write no files.
"""

from __future__ import annotations

import time
from collections.abc import Sequence

import cv2
import numpy as np
from pydantic import BaseModel, Field

from openshelf_os.iobox.iobox_localizer.geometry import Coordinate
from openshelf_os.iobox.iobox_localizer.image_alignment import (
    SUPPORT_GROW_PX,
    AlignmentImages,
    compare_to_calibration,
    find_shape,
    measure_shape,
    min_shape_radius_px,
)
from openshelf_os.iobox.iobox_localizer.io_cam_calibration import calibrate_frames
from openshelf_os.iobox.iobox_localizer.models import CalibrationConfig, UvcCamConfig

# Furthest the baseplate may be from where the calibration found it.
MAX_PLATE_SHIFT_PX = 2.0
# Brightness relative to the calibration picture. The camera's bright fault after a power
# cycle is about double; normal changes in the box's lighting stay well inside this.
GAIN_LIMITS = (0.67, 1.5)
# Gray levels a pixel varies by between frames. A good picture is about 0.4, that fault about 1.6.
MAX_NOISE = 1.2


class EmptyBoxCheck(BaseModel):
    """Whether a picture can stand in for the calibration's picture of the empty box."""

    problems: list[str] = Field(description="Why the picture was rejected; empty when it can be used.")
    noise: float | None = None
    exposure_gain: float | None = None
    plate_shift_px: float | None = None
    largest_change_px: int | None = Field(
        default=None, description="Longest side of the biggest area that differs from the calibration picture."
    )


class ItemDetection(BaseModel):
    """Everything calculated for one item picture. Sizes are at the scale of the baseplate."""

    detected: bool
    kind: str | None = None
    width_mm: float | None = None
    length_mm: float | None = None
    centroid_px: Coordinate | None = None
    centerline_delta_mm: float | None = None
    total_x_width_mm: float | None = None
    top_to_baseplate_bottom_mm: float | None = None
    size_px: Coordinate | None = None
    angle_deg: float | None = None
    support: float | None = None
    cap_diameter_px: float | None = None
    exposure_gain: float
    exposure_offset: float
    largest_change_px: int
    duration_ms: int


def average_frames(frames: Sequence[np.ndarray]) -> np.ndarray:
    """Return the mean of ``frames``: the same picture with less camera noise."""
    return np.mean(frames, axis=0).round().astype(np.uint8)


def _largest_change_px(images: AlignmentImages) -> int:
    """Return the longest side of the biggest connected area of changed pixels, 0 when nothing changed."""
    grown = cv2.dilate(images.binary, np.ones((SUPPORT_GROW_PX, SUPPORT_GROW_PX), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(grown)
    # The first row is the background.
    return int(stats[1:, [cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT]].max(initial=0))


def _plate_shift_px(found: CalibrationConfig.Measured, calibrated: CalibrationConfig.Measured) -> float:
    return max(
        abs(found.base_origin_px.x - calibrated.base_origin_px.x),
        abs(found.base_origin_px.y - calibrated.base_origin_px.y),
        abs(found.centerline_px - calibrated.centerline_px),
        abs(found.screw_pitch_px.x - calibrated.screw_pitch_px.x),
        abs(found.screw_pitch_px.y - calibrated.screw_pitch_px.y),
    )


def check_empty_box(frames: Sequence[np.ndarray], calibration: np.ndarray, config: UvcCamConfig) -> EmptyBoxCheck:
    """Check that ``frames`` show the empty box the ``calibration`` picture does.

    Always compared with the calibration, never with an earlier scan, so small errors cannot
    add up from scan to scan. ``config`` must be calibrated and is not changed.
    """
    measured = config.calibration_config.measured
    if measured is None:
        raise ValueError("the camera is not calibrated")

    result = EmptyBoxCheck(problems=[])
    result.noise = float(np.mean(np.std(np.stack(frames).astype(np.float32), axis=0)))
    if result.noise > MAX_NOISE:
        result.problems.append("noisy_picture")

    # Also fails when the frames disagree, as they do when a hand is moving through them.
    found = calibrate_frames(frames, config.model_copy(deep=True))
    if found.measured is None:
        result.problems.append("frames_differ" if found.inconsistent is True else "baseplate_not_found")
    else:
        result.plate_shift_px = _plate_shift_px(found.measured, measured)
        if result.plate_shift_px > MAX_PLATE_SHIFT_PX:
            result.problems.append("baseplate_moved")

    try:
        images = compare_to_calibration(average_frames(frames), calibration, config)
    except ValueError:
        result.problems.append("not_comparable")
        return result

    result.exposure_gain = images.exposure.gain
    if not GAIN_LIMITS[0] <= images.exposure.gain <= GAIN_LIMITS[1]:
        result.problems.append("brightness_changed")
    result.largest_change_px = _largest_change_px(images)
    if result.largest_change_px >= 2 * min_shape_radius_px(config):
        result.problems.append("box_not_empty")
    return result


def detect_item(image: np.ndarray, empty_box: np.ndarray, config: UvcCamConfig) -> ItemDetection:
    """Find the item in ``image`` by comparing it with ``empty_box``, and measure it.

    Raises ``ValueError`` when the two pictures cannot be compared or the camera is not calibrated.
    """
    started = time.monotonic()
    images = compare_to_calibration(image, empty_box, config)
    shape = find_shape(images, config)
    result = ItemDetection(
        detected=shape is not None,
        exposure_gain=images.exposure.gain,
        exposure_offset=images.exposure.offset,
        largest_change_px=_largest_change_px(images),
        duration_ms=0,
    )
    if shape is not None:
        found = measure_shape(shape, config)
        result.kind = shape.kind
        result.width_mm = found.width_mm
        result.length_mm = found.length_mm
        result.centroid_px = found.centroid_px
        result.centerline_delta_mm = found.centerline_delta_mm
        result.total_x_width_mm = found.total_x_width_mm
        result.top_to_baseplate_bottom_mm = found.top_to_baseplate_bottom_mm
        result.size_px = shape.size_px
        result.angle_deg = shape.angle_deg
        result.support = shape.support
        result.cap_diameter_px = shape.cap.size_px.x if shape.cap is not None else None
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result

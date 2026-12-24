from __future__ import annotations

import logging
import threading
import time
from typing import Union

import cv2
import numpy as np

from hardware.exceptions import CameraConfigError, CameraConnectionError, ImageError

logger = logging.getLogger(__name__)

# V4L2 menu value that turns auto-exposure off (V4L2_EXPOSURE_MANUAL).
V4L2_MANUAL_EXPOSURE = 1
# V4L2 menu value for the camera's normal auto-exposure (V4L2_EXPOSURE_APERTURE_PRIORITY).
V4L2_AUTO_EXPOSURE = 3
# Any gain other than the 0 the frames are taken with.
TEMPORARY_GAIN = 10
# How long auto-exposure runs before it is switched off again.
AUTO_EXPOSURE_RUN_S = 3.0
# Frames dropped after the last control change, so none taken with the old settings is used.
SETTLE_FRAMES = 3


class UvcCamera:
    def __init__(
        self,
        *,
        device: Union[str, int],
        width: int,
        height: int,
        fps: int,
        flip_horizontal: bool = False,
        buffer_size: int = 1,
        exposure_100us: int | None = None,
    ) -> None:
        """``exposure_100us`` fixes the exposure time (units of 0.1 ms) and turns off the camera's
        automatic image adjustments. None leaves the camera's controls as they are."""
        if width <= 0 or height <= 0 or fps <= 0 or buffer_size <= 0:
            raise CameraConfigError("camera width, height, fps, and buffer_size must be positive")
        if exposure_100us is not None and exposure_100us <= 0:
            raise CameraConfigError("camera exposure_100us must be positive")

        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.flip_horizontal = flip_horizontal
        self.buffer_size = buffer_size
        self.exposure_100us = exposure_100us
        self._capture: cv2.VideoCapture | None = None
        self._lock = threading.Lock()
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._capture is None or self._capture.isOpened() is False:
                self._capture = self._open_capture()

            self._started = True

    def stop(self) -> None:
        with self._lock:
            self._started = False
            self._release_locked()

    def _open_capture(self) -> cv2.VideoCapture:
        """Open and configure the device handle. Raises when the device cannot be opened."""
        capture = cv2.VideoCapture(self.device)
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        capture.set(cv2.CAP_PROP_FPS, self.fps)
        capture.set(cv2.CAP_PROP_BUFFERSIZE, self.buffer_size)

        if capture.isOpened() is False:
            capture.release()
            raise CameraConnectionError(f"failed to open UVC camera {self.device!r}")

        if self.exposure_100us is not None:
            self._lock_image_controls(capture, self.exposure_100us)

        return capture

    def _lock_image_controls(self, capture: cv2.VideoCapture, exposure_100us: int) -> None:
        """Fix the exposure and switch off automatic adjustments, so equal scenes give equal frames.

        After a power-up the Arducam OV9281 gives a bright, noisy image while it already reports
        the requested exposure and gain, and writing those same values again does not help. What
        does is changing the controls away and back while it streams, with the exposure last. The
        camera cannot tell us whether it is in that state, so this runs on every open and adds
        about ``AUTO_EXPOSURE_RUN_S`` to it.

        A control the camera refuses is logged, not raised: the frames are still usable.
        """
        refused: list[str] = []

        def apply(name: str, prop: int, value: int) -> None:
            if capture.set(prop, value) is False and name not in refused:
                refused.append(name)

        # The first read starts the stream.
        capture.read()
        apply("gain", cv2.CAP_PROP_GAIN, TEMPORARY_GAIN)
        apply("gain", cv2.CAP_PROP_GAIN, 0)
        apply("auto_exposure", cv2.CAP_PROP_AUTO_EXPOSURE, V4L2_AUTO_EXPOSURE)

        deadline = time.monotonic() + AUTO_EXPOSURE_RUN_S
        while time.monotonic() < deadline:
            if capture.read()[0] is False:
                break

        # Manual mode first: the exposure time is inactive while auto-exposure is on.
        apply("auto_exposure", cv2.CAP_PROP_AUTO_EXPOSURE, V4L2_MANUAL_EXPOSURE)
        # Auto-exposure can leave gain on the sensor while the camera still reports 0, and it
        # ignores a write of the value it reports. So write another one first, and let a frame
        # pass with it, so going back to 0 is a real change.
        apply("gain", cv2.CAP_PROP_GAIN, TEMPORARY_GAIN)
        capture.read()
        apply("gain", cv2.CAP_PROP_GAIN, 0)
        apply("auto_white_balance", cv2.CAP_PROP_AUTO_WB, 0)
        apply("backlight_compensation", cv2.CAP_PROP_BACKLIGHT, 0)
        apply("sharpness", cv2.CAP_PROP_SHARPNESS, 0)

        # A neighbouring value first, so the final write is a real change.
        neighbour = exposure_100us - 1 if exposure_100us > 1 else exposure_100us + 1
        apply("exposure_time", cv2.CAP_PROP_EXPOSURE, neighbour)
        apply("exposure_time", cv2.CAP_PROP_EXPOSURE, exposure_100us)

        for _ in range(SETTLE_FRAMES):
            if capture.read()[0] is False:
                break

        if refused:
            logger.warning("UVC camera %r refused image controls: %s", self.device, ", ".join(refused))

    def _release_locked(self) -> None:
        if self._capture is not None:
            self._capture.release()
            self._capture = None

    def capture_raw(self) -> np.ndarray:
        with self._lock:
            if self._started is False:
                raise CameraConnectionError("UVC camera is not started")

            # An unplugged USB camera's handle never reads again, even after a replug, so a failed
            # read drops it and the next call re-opens the device.
            if self._capture is None:
                self._capture = self._open_capture()

            ok, frame = self._capture.read()

            if ok is False or frame is None:
                self._release_locked()
                raise ImageError("failed to capture UVC camera frame")

        normalized = self._normalize_frame(frame)
        if self.flip_horizontal is True:
            normalized = cv2.flip(normalized, 1)

        return normalized

    def _normalize_frame(self, frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 2:
            return cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)

        if frame.ndim != 3:
            raise ImageError(f"unsupported frame shape: {frame.shape}")

        if frame.shape[2] == 1:
            return cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)

        if frame.shape[2] == 4:
            return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

        if frame.shape[2] == 3:
            return frame

        raise ImageError(f"unsupported frame channel count: {frame.shape[2]}")

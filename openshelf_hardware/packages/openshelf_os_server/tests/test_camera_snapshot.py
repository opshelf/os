"""A camera snapshot must show the cabinet after the request: integrations take it as the picture
of a finished command, so an older frame from the ring would show the robot mid-move."""

import asyncio
import time
from fractions import Fraction

import av
import cv2
import numpy as np
import pytest
from openshelf_os_server.core import camera as camera_module
from openshelf_os_server.core.camera import (
    ToolCameraStreamManager,
    capture_snapshot_jpeg,
)


def encoded_ramp(frames: int, gop: int) -> list[bytes]:
    """Annex-B H.264 access units of flat frames whose brightness is 8 * index."""
    try:
        encoder = av.CodecContext.create("libx264", "w")
    except Exception:
        pytest.skip("no H.264 encoder in this PyAV build")
    encoder.width, encoder.height, encoder.pix_fmt = 64, 48, "yuv420p"
    encoder.time_base = Fraction(1, 10)
    encoder.gop_size = gop
    encoder.options = {"bf": "0", "keyint_min": str(gop), "sc_threshold": "0", "repeat-headers": "1"}
    units = []
    for index in range(frames):
        frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), 8 * index, np.uint8), format="rgb24")
        frame.pts = index
        units += [bytes(packet) for packet in encoder.encode(frame)]
    units += [bytes(packet) for packet in encoder.encode(None)]
    return units


def brightness(jpeg: bytes) -> float:
    """Mean gray level of a JPEG."""
    return float(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE).mean())


@pytest.fixture
def ring_camera():
    """A running RTSP camera registered as `tool`, its NALU ring fed by the test."""
    manager = ToolCameraStreamManager(rtsp_url="rtsp://camera")
    manager.is_running = True
    manager.nalu_view_codec = "h264"
    camera_module.camera_registry["tool"] = manager
    yield manager
    camera_module.camera_registry.pop("tool", None)


@pytest.mark.asyncio
async def test_snapshot_is_a_picture_received_after_the_request_not_the_newest_in_the_ring(ring_camera):
    units = encoded_ramp(frames=20, gop=10)
    now = time.monotonic()
    # Frames 0-9 (dark) already sit in the ring; frames 10-19 (bright) arrive after the request.
    ring_camera.nalu_view_ring.extend((index / 10, units[index], now - 1.0 + index / 10) for index in range(10))

    async def feed() -> None:
        await asyncio.sleep(0.2)
        arrival = time.monotonic()
        ring_camera.nalu_view_ring.extend(
            (index / 10, units[index], arrival + (index - 10) / 100) for index in range(10, 20)
        )

    feeder = asyncio.create_task(feed())
    jpeg = await capture_snapshot_jpeg("tool")
    await feeder

    assert jpeg is not None
    # Frame 10 (gray level 80) at the earliest; the last ring frame before the request is 72.
    assert brightness(jpeg) > 76
    # The worker was never needed.
    assert ring_camera.process is None


@pytest.mark.asyncio
async def test_snapshot_after_a_stall_is_not_a_picture_from_before_the_request(ring_camera):
    units = encoded_ramp(frames=30, gop=10)
    now = time.monotonic()
    # Frames 0-9 came live, then the stream stalled for 1.5 s. Frames 10-23 were taken during the
    # stall and come in a burst after the request; frames 24-29 are live again.
    ring_camera.nalu_view_ring.extend((index / 10, units[index], now - 2.4 + index / 10) for index in range(10))

    async def feed() -> None:
        await asyncio.sleep(0.05)
        for index in range(10, 24):
            ring_camera.nalu_view_ring.append((index / 10, units[index], time.monotonic()))
        for index in range(24, 30):
            await asyncio.sleep(max(0.0, now - 2.4 + index / 10 - time.monotonic()))
            ring_camera.nalu_view_ring.append((index / 10, units[index], time.monotonic()))

    feeder = asyncio.create_task(feed())
    jpeg = await capture_snapshot_jpeg("tool")
    await feeder

    assert jpeg is not None
    # Frame 24 (gray level 192) at the earliest; the first frame of the burst is 80.
    assert brightness(jpeg) > 188


@pytest.mark.asyncio
async def test_priming_never_replaces_a_frame_the_mjpeg_worker_delivered(ring_camera):
    units = encoded_ramp(frames=10, gop=10)
    delivered = b"worker frame"
    ring_camera.latest_frame = delivered
    ring_camera.last_frame_at = time.monotonic()
    ring_camera.nalu_view_ring.extend((index / 10, unit, time.monotonic()) for index, unit in enumerate(units))

    assert await ring_camera.prime_mjpeg_frame(timeout=0.2) is False
    assert ring_camera.latest_frame is delivered


@pytest.mark.asyncio
async def test_a_viewer_right_after_another_never_gets_the_previous_viewers_frame(ring_camera):
    # The previous viewer's last frame is one second old, well inside stale_frame_timeout.
    ring_camera.latest_frame = b"previous viewer frame"
    ring_camera.last_frame_at = time.monotonic() - 1.0

    await ring_camera._release_mjpeg_worker()

    assert ring_camera.latest_frame is None
    assert ring_camera.mjpeg_path_stale() is True


@pytest.mark.asyncio
async def test_a_new_stream_viewer_gets_a_ring_picture_taken_after_it_asked(ring_camera):
    units = encoded_ramp(frames=20, gop=10)
    now = time.monotonic()
    ring_camera.nalu_view_ring.extend((index / 10, units[index], now - 1.0 + index / 10) for index in range(10))

    async def feed() -> None:
        await asyncio.sleep(0.2)
        arrival = time.monotonic()
        ring_camera.nalu_view_ring.extend(
            (index / 10, units[index], arrival + (index - 10) / 100) for index in range(10, 20)
        )

    feeder = asyncio.create_task(feed())
    assert await ring_camera.prime_mjpeg_frame(timeout=1.0) is True
    await feeder

    assert ring_camera.mjpeg_path_stale() is False
    assert brightness(ring_camera.latest_frame) > 76

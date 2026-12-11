"""The post-place check must judge a picture taken after the retract. A frame from before it shows
the tool still out and would pass a tray the withdrawal dragged back."""

from fractions import Fraction

import av
import numpy as np
import pytest

from openshelf_os_server.core.camera import ToolCameraStreamManager


def h264_encoder(width: int, height: int, gop: int):
    try:
        encoder = av.CodecContext.create("libx264", "w")
    except Exception:
        pytest.skip("no H.264 encoder in this PyAV build")
    encoder.width, encoder.height, encoder.pix_fmt = width, height, "yuv420p"
    encoder.time_base = Fraction(1, 10)
    encoder.gop_size = gop
    encoder.options = {
        "bf": "0",
        "keyint_min": str(gop),
        "sc_threshold": "0",
        "repeat-headers": "1",
    }
    return encoder


def encoded_ramp(frames: int, gop: int) -> tuple[list[bytes], bytes]:
    """Annex-B H.264 access units of flat frames whose brightness is 8 * index."""
    encoder = h264_encoder(64, 48, gop)
    units = []
    for index in range(frames):
        frame = av.VideoFrame.from_ndarray(
            np.full((48, 64, 3), 8 * index, np.uint8), format="rgb24"
        )
        frame.pts = index
        units += [bytes(packet) for packet in encoder.encode(frame)]
    units += [bytes(packet) for packet in encoder.encode(None)]
    return units, bytes(encoder.extradata or b"")


def encoded_texture(frames: int, gop: int) -> tuple[list[bytes], bytes]:
    """A 704x576 noise texture shifting every frame, so each P-frame carries slice data a decoder
    can conceal when it is damaged (a tiny frame loses its slice header instead)."""
    encoder = h264_encoder(704, 576, gop)
    texture = np.random.default_rng(0).integers(0, 256, (576, 704), np.uint8)
    units = []
    for index in range(frames):
        gray = np.roll(texture, (3 * index, 5 * index), (0, 1))
        frame = av.VideoFrame.from_ndarray(np.stack([gray] * 3, -1), format="rgb24")
        frame.pts = index
        units += [bytes(packet) for packet in encoder.encode(frame)]
    units += [bytes(packet) for packet in encoder.encode(None)]
    return units, bytes(encoder.extradata or b"")


@pytest.mark.asyncio
async def test_frame_is_the_first_received_after_the_retract_decoded_from_its_key_frame():
    units, extradata = encoded_ramp(frames=30, gop=10)
    manager = ToolCameraStreamManager(rtsp_url="rtsp://camera")
    manager.is_running = True
    manager.nalu_view_codec = "h264"
    manager.nalu_extradata = extradata or None
    manager.nalu_view_ring.extend(
        (index / 10, unit, 100.0 + index / 10) for index, unit in enumerate(units)
    )

    frame = await manager.decode_gray_after(101.45, timeout=0.1)

    assert frame is not None
    assert frame.arrival == pytest.approx(101.5)
    # Frame 15, decoded from the key frame at 10: its luma matches 8 * 15 in RGB.
    expected = np.full((48, 64, 3), 8 * 15, np.uint8)
    expected_luma = (
        av.VideoFrame.from_ndarray(expected, format="rgb24")
        .reformat(format="gray")
        .to_ndarray()
    )
    assert abs(float(frame.gray.mean()) - float(expected_luma.mean())) < 3
    assert frame.access_units == 6

    # Nothing received after the retract yet: no frame, never an older one.
    assert await manager.decode_gray_after(200.0, timeout=0.05) is None


@pytest.mark.asyncio
async def test_the_wait_runs_from_the_target_time_not_from_the_call():
    import asyncio
    import time

    units, extradata = encoded_ramp(frames=10, gop=10)
    manager = ToolCameraStreamManager(rtsp_url="rtsp://camera")
    manager.is_running = True
    manager.nalu_view_codec = "h264"
    manager.nalu_extradata = extradata or None
    target = time.monotonic() + 0.5

    async def feed() -> None:
        # Arrives well after `timeout` from the call, but within `timeout` of the target.
        await asyncio.sleep(0.6)
        manager.nalu_view_ring.extend(
            (index / 10, unit, time.monotonic()) for index, unit in enumerate(units)
        )

    feeder = asyncio.create_task(feed())
    frame = await manager.decode_gray_after(target, timeout=0.3)
    await feeder

    assert frame is not None

    # A target already past still waits `timeout` from now, not zero and not from the target.
    manager.nalu_view_ring.clear()
    started = time.monotonic()
    assert await manager.decode_gray_after(started - 10.0, timeout=0.3) is None
    assert 0.25 < time.monotonic() - started < 1.0


def queued_manager(
    units: list[bytes],
    extradata: bytes,
    skip: set[int] = frozenset(),
    pts_step=lambda index: index / 10,
) -> ToolCameraStreamManager:
    """A manager fed through the worker queue, as on the robot; `skip` are units the drop-oldest
    queue lost after the worker numbered them."""
    import queue
    import time

    base = time.monotonic() - 3.0
    manager = ToolCameraStreamManager(rtsp_url="rtsp://camera")
    manager.is_running = True
    manager.nalu_queue = queue.Queue()
    manager.nalu_queue.put(("view", "meta", 0.0, 0.0, (64, 48, 10.0, "h264")))
    manager.nalu_queue.put(("view", "config", 0.0, 0.0, extradata))
    for index, unit in enumerate(units):
        if index not in skip:
            manager.nalu_queue.put(
                ("view", "au", pts_step(index), base + index / 10, (unit, index + 1))
            )
    manager._drain_nalu_queue()
    assert len(manager.nalu_view_ring) == len(units) - len(skip)
    manager.base = base
    return manager


@pytest.mark.asyncio
async def test_a_damaged_frame_is_no_frame_not_the_one_before_it():
    units, extradata = encoded_ramp(frames=30, gop=10)
    units[15] = units[15][: len(units[15]) // 2]

    manager = queued_manager(units, extradata)

    assert await manager.decode_gray_after(manager.base + 1.45, timeout=0.1) is None
    # Frame 14, intact, still decodes: only the damaged unit is refused.
    assert await manager.decode_gray_after(manager.base + 1.35, timeout=0.1) is not None


@pytest.mark.asyncio
async def test_units_the_queue_dropped_before_the_target_are_no_frame_not_a_picture_on_the_wrong_reference():
    units, extradata = encoded_ramp(frames=30, gop=10)

    manager = queued_manager(units, extradata, skip={12, 13})

    assert await manager.decode_gray_after(manager.base + 1.45, timeout=0.1) is None
    # The next GOP starts on its own key frame: the loss no longer matters there.
    assert await manager.decode_gray_after(manager.base + 2.45, timeout=0.1) is not None


@pytest.mark.asyncio
async def test_a_camera_changing_frame_rate_is_not_a_loss():
    units, extradata = encoded_ramp(frames=30, gop=10)

    # lb4a-3 drops from 24 to 15 fps while the gantry moves.
    manager = queued_manager(
        units,
        extradata,
        pts_step=lambda index: (
            index / 24 if index < 13 else 13 / 24 + (index - 13) / 15
        ),
    )

    frame = await manager.decode_gray_after(manager.base + 1.45, timeout=0.1)
    assert frame is not None
    assert frame.access_units == 6


@pytest.mark.asyncio
async def test_a_concealed_damaged_picture_is_no_frame_not_a_plausible_one():
    units, extradata = encoded_texture(frames=12, gop=15)
    # Unit 8 is received first at or after base + 0.75, decoded from the key frame at unit 0.
    target = 0.75

    intact = queued_manager(units, extradata)
    frame = await intact.decode_gray_after(intact.base + target, timeout=0.1)
    assert frame is not None
    assert frame.access_units == 9

    # FFmpeg conceals both damages below and still returns a picture, flagged is_corrupt.
    flipped = list(units)
    damaged = bytearray(flipped[8])
    middle = len(damaged) // 2
    for offset in range(middle, middle + 64):
        damaged[offset] ^= 0xFF
    flipped[8] = bytes(damaged)
    manager = queued_manager(flipped, extradata)
    assert await manager.decode_gray_after(manager.base + target, timeout=0.1) is None

    # A truncated intermediate unit taints every picture decoded on top of it.
    truncated = list(units)
    truncated[4] = truncated[4][: len(truncated[4]) * 6 // 10]
    manager = queued_manager(truncated, extradata)
    assert await manager.decode_gray_after(manager.base + target, timeout=0.1) is None

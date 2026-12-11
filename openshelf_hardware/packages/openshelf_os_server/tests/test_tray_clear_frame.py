"""The post-place check must judge a picture taken after the retract. A frame from before it shows
the tool still out and would pass a tray the withdrawal dragged back."""

from fractions import Fraction

import av
import numpy as np
import pytest

from openshelf_os_server.core.camera import ToolCameraStreamManager


def encoded_ramp(frames: int, gop: int) -> tuple[list[bytes], bytes]:
    """Annex-B H.264 access units of flat frames whose brightness is 8 * index."""
    try:
        encoder = av.CodecContext.create("libx264", "w")
    except Exception:
        pytest.skip("no H.264 encoder in this PyAV build")
    encoder.width, encoder.height, encoder.pix_fmt = 64, 48, "yuv420p"
    encoder.time_base = Fraction(1, 10)
    encoder.gop_size = gop
    encoder.options = {
        "bf": "0",
        "keyint_min": str(gop),
        "sc_threshold": "0",
        "repeat-headers": "1",
    }
    units = []
    for index in range(frames):
        frame = av.VideoFrame.from_ndarray(
            np.full((48, 64, 3), 8 * index, np.uint8), format="rgb24"
        )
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

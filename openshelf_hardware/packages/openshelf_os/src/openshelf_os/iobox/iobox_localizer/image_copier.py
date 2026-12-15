"""Copy a single frame from a device's IO box camera into ``test_images/``.

Runs on a developer machine and reaches the device through the provisioning
repo's ``./remote`` helper (relay ssh), so no ssh details are needed here.

Two ways to grab the frame:

* ``api`` (default): ask the running API for a sizer frame
  (``GET /api/iobox/sizer/frame.jpg``). The API's sizer holds ``/dev/video0``
  open while it runs, so this is the only way to read the camera without
  stopping it. Needs the sizer enabled on the device. Development-mode devices
  need no login; elsewhere pass a user access token with ``--token`` or
  ``OPSHELF_API_TOKEN``.
* ``direct``: open the video device inside the API container with OpenCV.
  Only works when nothing else holds the camera (sizer disabled).

Usage::

    python image_copier.py                 # lb4a-3, via the API
    python image_copier.py --direct        # lb4a-3, open /dev/video0 directly
    python image_copier.py --device lb4a-1 --out /tmp/frames
    python image_copier.py --filename empty_box   # saves test_images/empty_box.jpg
"""

from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_DEVICE = "lb4a-3"
DEFAULT_VIDEO_DEVICE = "/dev/video0"
DEFAULT_OUT_DIR = Path(__file__).with_name("test_images")
# This file sits at <repos>/os/openshelf_hardware/packages/openshelf_os/src/openshelf_os/iobox/iobox_localizer/.
DEFAULT_PROVISIONING_DIR = Path(__file__).resolve().parents[8] / "provisioning"
OS_REPO_ON_DEVICE = "/opt/opshelf/repos/openshelf_os"
API_FRAME_URL = "http://127.0.0.1:8000/api/iobox/sizer/frame.jpg"

BEGIN = "===IMAGE_BEGIN==="
END = "===IMAGE_END==="

# Runs inside the API container; prints the JPEG as base64 between the markers.
DIRECT_CAPTURE_SCRIPT = f"""
import base64, sys, cv2
cap = cv2.VideoCapture(sys.argv[1])
if not cap.isOpened():
    sys.exit("could not open " + sys.argv[1] + " (is the API's sizer holding it?)")
for _ in range(5):
    cap.read()  # let exposure settle
ok, frame = cap.read()
cap.release()
if not ok or frame is None:
    sys.exit("camera returned no frame")
ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
if not ok:
    sys.exit("JPEG encoding failed")
print("{BEGIN}")
print(base64.b64encode(jpeg.tobytes()).decode())
print("{END}")
"""


def _api_command(token: str | None) -> str:
    auth = f"-H 'Authorization: Bearer {token}' " if token else ""
    return (
        "f=$(mktemp); "
        f"code=$(curl -s --max-time 20 {auth}-o \"$f\" -w '%{{http_code}}' {API_FRAME_URL}); "
        f"if [ \"$code\" = 200 ]; then echo {BEGIN}; base64 -w0 \"$f\"; echo; echo {END}; "
        "else echo \"frame request answered HTTP $code: $(head -c 300 \"$f\")\" >&2; fi; "
        "rm -f \"$f\""
    )


def _direct_command(video_device: str) -> str:
    return (
        f"cd {OS_REPO_ON_DEVICE} && docker compose exec -T -w /app/openshelf_hardware api "
        f"uv run --no-sync python - {video_device}"
    )


def _decode(stdout: str) -> bytes:
    if BEGIN not in stdout or END not in stdout:
        raise RuntimeError("no image in the device's answer")
    payload = stdout.split(BEGIN, 1)[1].split(END, 1)[0]
    return base64.b64decode("".join(payload.split()))


def copy_image(
    device: str,
    out_dir: Path,
    *,
    filename: str | None = None,
    direct: bool = False,
    video_device: str = DEFAULT_VIDEO_DEVICE,
    token: str | None = None,
    provisioning_dir: Path = DEFAULT_PROVISIONING_DIR,
) -> Path:
    """Grab one frame from ``device`` and save it as a JPEG in ``out_dir``; returns its path.

    ``filename`` names the saved file (``.jpg`` is added when it has no suffix) and
    overwrites a file of that name; without it the name is
    ``<device>_<source>_<timestamp>.jpg``.
    """
    if filename is not None and Path(filename).name != filename:
        raise ValueError(f"filename {filename!r} must be a bare file name; use --out for the folder")

    remote = provisioning_dir / "remote"
    if not remote.is_file():
        raise FileNotFoundError(
            f"{remote} not found; set OPSHELF_PROVISIONING_DIR to the provisioning checkout"
        )

    command = _direct_command(video_device) if direct else _api_command(token)
    result = subprocess.run(
        [str(remote), device, "-t", command],
        cwd=provisioning_dir,
        input=DIRECT_CAPTURE_SCRIPT if direct else "",
        capture_output=True,
        text=True,
        timeout=120,
        check=False,  # the image markers, not the exit code, decide success
    )
    try:
        image = _decode(result.stdout)
    except RuntimeError as exc:
        detail = result.stderr.strip() or result.stdout.strip()[-500:]
        raise RuntimeError(f"{exc}: {detail}") from None

    out_dir.mkdir(parents=True, exist_ok=True)
    if filename is not None:
        name = filename if Path(filename).suffix else f"{filename}.jpg"
    else:
        source = Path(video_device).name if direct else "sizer"
        name = f"{device}_{source}_{datetime.now():%Y%m%d_%H%M%S}.jpg"
    path = out_dir / name
    path.write_bytes(image)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--device", default=DEFAULT_DEVICE, help="device alias or id")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="folder to save into")
    parser.add_argument(
        "--direct",
        action="store_true",
        help="open the video device directly instead of asking the API (sizer must be off)",
    )
    parser.add_argument("--video-device", default=DEFAULT_VIDEO_DEVICE)
    parser.add_argument(
        "--token",
        default=os.getenv("OPSHELF_API_TOKEN"),
        help="user access token for non-development devices (default: $OPSHELF_API_TOKEN)",
    )
    parser.add_argument(
        "--provisioning-dir",
        type=Path,
        default=Path(os.getenv("OPSHELF_PROVISIONING_DIR", DEFAULT_PROVISIONING_DIR)),
    )
    parser.add_argument(
        "--filename",
        default="new_file.jpg",
        help="name of the saved image inside --out; an existing file is overwritten",
    )
    args = parser.parse_args()

    try:
        path = copy_image(
            args.device,
            args.out,
            filename=args.filename,
            direct=args.direct,
            video_device=args.video_device,
            token=args.token,
            provisioning_dir=args.provisioning_dir,
        )
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

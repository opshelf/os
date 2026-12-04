"""Image processing entry point for the IO box localizer.

Reads ``vision_config.yaml`` and, if the camera is not calibrated yet, runs the
calibration on a test image from ``test_images/``: the measured values are
saved back to the YAML, and an annotated copy of the image is saved to
``processed_images/<image name>/calibration.png`` and shown in a window. A config that is already
calibrated is left alone unless ``--recalibrate`` is given.

Usage::

    python image_processing.py                         # calibrate from empty_box.jpg if needed
    python image_processing.py --recalibrate           # calibrate again even if calibrated
    python image_processing.py --image other.jpg --no-show
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

from openshelf_os.iobox_localizer.calibration import calibrate
from openshelf_os.iobox_localizer.models import (
    DEFAULT_CONFIG_PATH,
    load_vision_config,
    save_vision_config,
)

HERE = Path(__file__).parent
TEST_IMAGES_DIR = HERE / "test_images"
PROCESSED_IMAGES_DIR = HERE / "processed_images"


def output_dir(source: Path) -> Path:
    """Return (and create) the folder for outputs made from ``source``: ``processed_images/<image name>/``."""
    directory = PROCESSED_IMAGES_DIR / source.stem
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def sobel_xy(image: np.ndarray, ksize: int = 3) -> np.ndarray:
    """Return the Sobel gradient magnitude of ``image`` as an 8-bit grayscale image.

    The X and Y derivatives are computed separately and combined as
    ``sqrt(gx² + gy²)``, so edges of every orientation show up; the result is
    stretched to the full 0-255 range.
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=ksize)
    gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=ksize)
    magnitude = cv2.magnitude(gx, gy)
    return cv2.normalize(magnitude, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)


def show(title: str, image: np.ndarray) -> None:
    """Show ``image`` in a window until a key is pressed, the window is closed, or Ctrl+C.

    ``cv2.waitKey(0)`` would block until a key reaches the window: closing the
    window does not end it, and Python cannot handle Ctrl+C while it blocks. Short
    waits in a loop give both a chance to work.
    """
    cv2.namedWindow(title, cv2.WINDOW_NORMAL)
    cv2.imshow(title, image)
    try:
        while True:
            if cv2.waitKey(100) != -1:
                break
            if cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
                break
    except KeyboardInterrupt:
        pass
    finally:
        cv2.destroyAllWindows()
        cv2.waitKey(1)  # let macOS process the close so the window actually disappears


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="vision config YAML to read and update with the measured values",
    )
    parser.add_argument("--image", default="empty_box.jpg", help="calibration image inside test_images/")
    parser.add_argument("--ksize", type=int, default=3, choices=(1, 3, 5, 7), help="Sobel kernel size")
    parser.add_argument("--recalibrate", action="store_true", help="calibrate even if the config is calibrated")
    parser.add_argument("--no-show", action="store_true", help="save only, do not open a window")
    args = parser.parse_args()

    config = load_vision_config(args.config)

    if config.calibration_config.is_calibrated and args.recalibrate is False:
        mm_per_px = config.calibration_config.mm_per_px
        print(
            f"{args.config} is already calibrated ({mm_per_px.x:.3f} x {mm_per_px.y:.3f} mm/px); "
            "skipping calibration (use --recalibrate to run it again)"
        )
        return 0

    source = TEST_IMAGES_DIR / args.image
    image = cv2.imread(str(source), cv2.IMREAD_COLOR)
    if image is None:
        print(f"error: could not read {source}", file=sys.stderr)
        return 1

    result = calibrate(image, config, ksize=args.ksize)

    output = output_dir(source) / "calibration.png"
    cv2.imwrite(str(output), result.annotated)
    print(f"annotated image: {output}")

    if result.measured is None:
        print(f"calibration failed: {result.failure}; {args.config} not updated", file=sys.stderr)
    else:
        measured = result.measured
        print(
            f"screw pitch {measured.screw_pitch_px.x:.1f} x {measured.screw_pitch_px.y:.1f} px, "
            f"base origin ({measured.base_origin_px.x:.0f}, {measured.base_origin_px.y:.0f}), "
            f"size {measured.base_size_px.x:.0f} x {measured.base_size_px.y:.0f} px, "
            f"centerline {measured.centerline_px:.1f}"
        )
        print(f"calibrated: {save_vision_config(config, args.config)}")

    if args.no_show is False:
        show(f"{source.name} - calibration (press any key)", result.annotated)

    return 0 if result.succeeded else 1


if __name__ == "__main__":
    sys.exit(main())

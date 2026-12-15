"""Image processing entry point for the IO box localizer.

Starts from the default camera settings, or from ``robot.io.usb_camera`` in the
``config.json`` given with ``--config``. If those are not calibrated yet, the
calibration runs on a test image from ``test_images/``, and an annotated copy of
the image is saved to ``processed_images/<image name>/calibration.png`` and shown
in a window. The measured values are used for this run only: this script never
writes ``config.json``. Settings that are already calibrated are used as they are
unless ``--recalibrate`` is given.

Each input image named after the options is then compared with the
calibration image and searched for an item outline (see ``image_alignment``).
The result is saved to ``processed_images/<image name>/final.png``: the
detected shape in green with its centroid in red, plus the calibrated baseplate
rectangle in red and its centerline in yellow.

Usage::

    python image_processing.py                         # calibrate from empty_box.jpg
    python image_processing.py --config config.json    # use a device's settings and calibration
    python image_processing.py --config config.json --recalibrate
    python image_processing.py --image other.jpg --no-show
    python image_processing.py bottle_small_center.jpg bottle_medium_off.jpg --no-show
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np

from openshelf_os.config import ConfigError, load_config_file
from openshelf_os.iobox.iobox_localizer.io_cam_calibration import (
    CENTER_LINE_COLOR,
    RECTANGLE_COLOR,
    calibrate,
)
from openshelf_os.iobox.iobox_localizer.models import UvcCamConfig

HERE = Path(__file__).parent
TEST_IMAGES_DIR = HERE / "test_images"
PROCESSED_IMAGES_DIR = HERE / "processed_images"


def output_dir(source: Path) -> Path:
    """Return (and create) the folder for outputs made from ``source``: ``processed_images/<image name>/``."""
    directory = PROCESSED_IMAGES_DIR / source.stem
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def load_camera_config(path: Path | None) -> UvcCamConfig:
    """Return ``robot.io.usb_camera`` from the ``config.json`` at ``path``, or the defaults without one."""
    if path is None:
        return UvcCamConfig()
    return load_config_file(path).robot.io.usb_camera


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


def draw_baseplate(image: np.ndarray, config: UvcCamConfig) -> np.ndarray:
    """Return a copy of ``image`` with the calibrated baseplate rectangle in red and its centerline in yellow.

    Raises ``ValueError`` when the config has no calibration measurements.
    """
    measured = config.calibration_config.measured
    if config.calibration_config.is_calibrated is False or measured is None:
        raise ValueError("the camera is not calibrated")
    left = round(measured.base_origin_px.x)
    bottom = round(measured.base_origin_px.y)
    right = round(measured.base_origin_px.x + measured.base_size_px.x)
    top = round(measured.base_origin_px.y - measured.base_size_px.y)
    center = round(measured.centerline_px)

    annotated = image.copy() if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    cv2.rectangle(annotated, (left, top), (right, bottom), RECTANGLE_COLOR, 2)
    cv2.line(annotated, (center, top), (center, bottom), CENTER_LINE_COLOR, 2)
    return annotated


def localize(source: Path, calibration_image: np.ndarray, config: UvcCamConfig, *, ksize: int = 3) -> np.ndarray:
    """Find the item outline in the test image ``source`` and save ``final.png`` for it.

    The final image is the input with the calibrated baseplate rectangle and
    centerline, and the detected shape outline and centroid over them. Returns it.
    Raises ``FileNotFoundError`` for an unreadable image and ``ValueError`` for
    an uncalibrated config.
    """
    # Imported here: image_alignment imports this module's helpers at load time.
    from openshelf_os.iobox.iobox_localizer.image_alignment import (
        compare_to_calibration,
        find_shape,
        overlay,
    )

    image = cv2.imread(str(source), cv2.IMREAD_COLOR)
    if image is None:
        raise FileNotFoundError(f"could not read {source}")

    images = compare_to_calibration(image, calibration_image, config, ksize=ksize)
    shape = find_shape(images, config)
    # Baseplate first, so the shape outline and centroid dot stay visible on top of it.
    final = overlay(replace(images, input=draw_baseplate(images.input, config)), shape)

    output = output_dir(source) / "final.png"
    cv2.imwrite(str(output), final)
    if shape is None:
        found = "no shape found"
    else:
        found = f"{shape.kind} at ({shape.center.x:.1f}, {shape.center.y:.1f}), support {shape.support:.2f}"
    print(f"{source.name}: {found} -> {output}")
    return final


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "images",
        nargs="*",
        help="input images inside test_images/ to localize and save final.png for",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="config.json to read robot.io.usb_camera from (default: the default settings, uncalibrated)",
    )
    parser.add_argument("--image", default="empty_box.jpg", help="calibration image inside test_images/")
    parser.add_argument("--ksize", type=int, default=3, choices=(1, 3, 5, 7), help="Sobel kernel size")
    parser.add_argument("--recalibrate", action="store_true", help="calibrate even if the config is calibrated")
    parser.add_argument("--no-show", action="store_true", help="save only, do not open a window")
    args = parser.parse_args()

    try:
        config = load_camera_config(args.config)
    except (ConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    source = TEST_IMAGES_DIR / args.image
    image = cv2.imread(str(source), cv2.IMREAD_COLOR)
    if image is None:
        print(f"error: could not read {source}", file=sys.stderr)
        return 1

    if config.calibration_config.is_calibrated and args.recalibrate is False:
        mm_per_px = config.calibration_config.mm_per_px
        print(
            f"{args.config} is already calibrated ({mm_per_px.x:.3f} x {mm_per_px.y:.3f} mm/px); "
            "skipping calibration (use --recalibrate to run it again)"
        )
        return _localize_all(args, image, config)

    result = calibrate(image, config, ksize=args.ksize)

    output = output_dir(source) / "calibration.png"
    cv2.imwrite(str(output), result.annotated)
    print(f"annotated image: {output}")

    if result.measured is None:
        print(f"calibration failed: {result.failure}", file=sys.stderr)
    else:
        measured = result.measured
        print(
            f"screw pitch {measured.screw_pitch_px.x:.1f} x {measured.screw_pitch_px.y:.1f} px, "
            f"base origin ({measured.base_origin_px.x:.0f}, {measured.base_origin_px.y:.0f}), "
            f"size {measured.base_size_px.x:.0f} x {measured.base_size_px.y:.0f} px, "
            f"centerline {measured.centerline_px:.1f}"
        )

    if args.no_show is False:
        show(f"{source.name} - calibration (press any key)", result.annotated)

    if result.succeeded is False:
        return 1
    return _localize_all(args, image, config)


def _localize_all(args: argparse.Namespace, calibration_image: np.ndarray, config: UvcCamConfig) -> int:
    """Run :func:`localize` on every input image; return 1 if any could not be processed."""
    status = 0
    for name in args.images:
        try:
            final = localize(TEST_IMAGES_DIR / name, calibration_image, config, ksize=args.ksize)
        except (FileNotFoundError, ValueError) as exc:
            print(f"error: {name}: {exc}", file=sys.stderr)
            status = 1
            continue
        if args.no_show is False:
            show(f"{name} - final (press any key)", final)
    return status


if __name__ == "__main__":
    sys.exit(main())

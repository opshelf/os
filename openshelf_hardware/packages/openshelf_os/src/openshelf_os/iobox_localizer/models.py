"""Vision configuration for the IO box localizer.

The tunables live in ``vision_config.yaml`` next to this module. They are
loaded into :class:`UvcCamConfig` with :func:`load_vision_config` and written
back with :func:`save_vision_config`.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from openshelf_os.utils.coordinate import Coordinate

DEFAULT_CONFIG_PATH = Path(__file__).with_name("vision_config.yaml")


class CalibrationConfig(BaseModel):
    """Model to calibrate the camera relative to the baseplate."""

    class Constants(BaseModel):
        """Constants used in the calibration process."""

        model_config = ConfigDict(extra="forbid")

        camera_height_mm: float = Field(
            default=585.0,
            gt=0,
            description="Tape-measured lens-to-ground distance in mm, used during ground calibration.",
        )
        screw_pitch_mm: Coordinate = Field(
            default=Coordinate(x=55, y=165.7),
            description="Measured distance between the baseplate screw centers, in mm.",
        )

    class Measured(BaseModel):
        """Measured values from the calibration process."""

        model_config = ConfigDict(extra="forbid")

        screw_pitch_px: Coordinate = Field(
            description="Measured distance between the baseplate screw centers, in pixels.",
        )
        base_origin_px: Coordinate = Field(
            description="Measured pixel coordinates of the baseplate origin (bottom-left corner) in the image.",
        )
        base_size_px: Coordinate = Field(
            description="Measured pixel width and height of the baseplate in the image.",
        )
        centerline_px: float = Field(
            description="Measured pixel x-coordinate of the baseplate centerline in the image.",
        )
        screw_radius_px: float | None = Field(
            default=None,
            gt=0,
            description=(
                "Mean pixel radius of the four baseplate screws; sets the smallest item outline "
                "worth detecting. None in configs calibrated before it was measured."
            ),
        )

    class Calculated(BaseModel):
        """Calculated values derived from the calibration process."""

        model_config = ConfigDict(extra="forbid")

    model_config = ConfigDict(extra="forbid")

    constants: Constants = Field(
        description="Constants used in the calibration process.",
    )
    measured: Measured | None = Field(
        default=None,
        description="Measured values from the calibration process; None until measured.",
    )
    calculated: Calculated | None = Field(
        default=None,
        description="Calculated values derived from the calibration process; None until calculated.",
    )
    calibrated: bool = Field(
        default=False,
        description="True once a calibration run has completed; set with set_calibrated().",
    )

    @model_validator(mode="after")
    def _calibrated_needs_measurements(self) -> CalibrationConfig:
        """Reject a config marked calibrated that has no measured values."""
        if self.calibrated is True and self.measured is None:
            raise ValueError("calibrated is true but measured is empty")
        return self

    @property
    def is_calibrated(self) -> bool:
        """Return True if the camera has been calibrated, False otherwise."""
        return self.calibrated

    def set_calibrated(self) -> None:
        """Mark the calibration complete. Requires the measured values to be set."""
        if self.measured is None:
            raise ValueError("cannot mark calibrated before the measured values are set")
        self.calibrated = True

    @property
    def mm_per_px(self) -> Coordinate:
        """Return the millimeters per pixel in the x and y directions."""
        if self.is_calibrated is False or self.measured is None:
            raise ValueError("the camera is not calibrated")
        return Coordinate(
            x=self.constants.screw_pitch_mm.x / self.measured.screw_pitch_px.x,
            y=self.constants.screw_pitch_mm.y / self.measured.screw_pitch_px.y,
        )


class CameraParams(BaseModel):
    """Camera parameters for the IO box localizer."""

    model_config = ConfigDict(extra="forbid")

    fps: int = Field(default=100, gt=0, description="Requested capture frame rate.")
    flip_horizontal: bool = Field(default=True, description="Mirror each frame horizontally.")
    buffer_size: int = Field(
        default=1, gt=0, description="Number of frames the capture driver buffers."
    )


class UvcCamConfig(BaseModel):
    """Tunables for the IO box localizer camera and calibration.

    Unknown keys are rejected so a misspelled field in the YAML fails loudly
    instead of silently falling back to its default.
    """

    model_config = ConfigDict(extra="forbid")

    device: str = Field(
        description="Device path, such as /dev/video0.",
    )
    camera_params: CameraParams = Field(
        description="Camera parameters for the IO box localizer.",
    )
    calibration_config: CalibrationConfig = Field(
        description="Calibration parameters for the camera and baseplate.",
    )
    enable_calibration: bool = Field(
        default=True,
        description="Whether to run the calibration process on startup if the camera is not calibrated.",
    )


def load_vision_config(path: str | Path = DEFAULT_CONFIG_PATH) -> UvcCamConfig:
    """Read a localizer vision config YAML file and validate it.

    Optional keys missing from the file take the model's defaults; ``device``,
    ``camera_params`` and ``calibration_config`` (with its ``constants``) are
    required.

    Args:
        path: YAML file to read. Defaults to the ``vision_config.yaml``
            bundled next to this module.
    """
    with Path(path).open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return UvcCamConfig.model_validate(data)


def save_vision_config(config: UvcCamConfig, path: str | Path = DEFAULT_CONFIG_PATH) -> Path:
    """Overwrite a localizer vision config YAML file with ``config``.

    The config is validated again before anything is written, and the file is
    replaced atomically (written to a temporary file next to it, then renamed),
    so a failed write never leaves a half-written config. Comments in the old
    file are not kept.

    Args:
        config: The config to write.
        path: YAML file to overwrite. Defaults to the ``vision_config.yaml``
            bundled next to this module.

    Returns:
        The path written.
    """
    target = Path(path)
    data = UvcCamConfig.model_validate(config.model_dump()).model_dump(mode="json")
    text = "# IO box localizer config\n\n" + yaml.safe_dump(data, sort_keys=False)

    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(target)
    return target

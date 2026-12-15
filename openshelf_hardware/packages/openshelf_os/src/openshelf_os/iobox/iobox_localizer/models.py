"""Vision configuration for the IO box localizer.

:class:`UvcCamConfig` is the ``robot.io.usb_camera`` section of ``config.json``.
It is read and written with the rest of that file, through the config store.
This module is imported by ``openshelf_os.config.models``, so it must not import
``openshelf_os.config``.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openshelf_os.iobox.iobox_localizer.geometry import Coordinate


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
        default_factory=Constants,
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
    exposure_100us: int | None = Field(
        default=None,
        ge=1,
        le=5000,
        description=(
            "Fixed exposure time in units of 0.1 ms, with the camera's automatic adjustments off. "
            "None leaves the camera on its own (automatic) settings."
        ),
    )


class UvcCamConfig(BaseModel):
    """Settings and calibration of the IO box camera.

    The IO box sizer opens the camera with ``device`` and ``camera_params`` from
    here, and takes only the frame size from ``robot.io.sizer.camera``. Changes
    apply when the camera is next opened.

    Unknown keys are ignored at this level only, so a config that still has the
    old ``usb_index``, ``usb_fourcc`` and ``usb_exposure`` keys keeps loading.
    """

    device: str | int = Field(
        default="/dev/video0", description="Camera device path or index to open."
    )
    camera_params: CameraParams = Field(
        default_factory=CameraParams,
        description="Camera parameters for the IO box localizer.",
    )
    calibration_config: CalibrationConfig = Field(
        default_factory=CalibrationConfig,
        description="Calibration parameters for the camera and baseplate.",
    )
    enable_calibration: bool = Field(
        default=True,
        description="Whether to run the calibration process on startup if the camera is not calibrated.",
    )

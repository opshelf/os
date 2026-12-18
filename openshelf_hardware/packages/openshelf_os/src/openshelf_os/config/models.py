from __future__ import annotations

from typing import (
    Any,
    Iterable,
    List,
    Literal,
    Optional,
    Tuple,
    Union,
)

from pydantic import BaseModel, Field, field_validator, model_validator

from openshelf_os.config.types import TwoInt
from openshelf_os.config.laser_scan import LaserScanConfig
from openshelf_os.config.motor_models import MotorId, MotorName, Motors
from openshelf_os.config.bus_models import ModbusBusConfig
from openshelf_os.cherry_picker.models import CherryPickerConfig
from openshelf_os.serial_ports import (
    LASER_PORT_CANDIDATES,
    MOTOR_PORT_CANDIDATES,
    SCALE_PORT_CANDIDATES,
)


def _pair_len2(
    v: List[Union[int, float]], name: str
) -> Tuple[Union[int, float], Union[int, float]]:
    if isinstance(v, (list, tuple)) is False or len(v) != 2:
        raise ValueError(f"{name} must be a 2-element list/tuple")
    return v[0], v[1]


def _ints(values: Any, name: str) -> Tuple[int, ...]:
    # int() raises TypeError on null/list items, which pydantic does not wrap into a field issue
    try:
        return tuple(int(item) for item in values)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} values must be numbers") from None


class PoeCamera(BaseModel):
    url: str = ""


class UsbCamera(BaseModel):
    usb_index: int = Field(..., ge=0)
    usb_fourcc: str = Field(..., min_length=1)
    usb_exposure: Union[int, float]


class IOBoxSizerCameraConfig(BaseModel):
    device: Union[str, int] = "/dev/video0"
    width: int = Field(1280, gt=0)
    height: int = Field(720, gt=0)
    fps: int = Field(100, gt=0)
    flip_horizontal: bool = True
    buffer_size: int = Field(1, gt=0)


class IOBoxSizerToFConfig(BaseModel):
    ftdi_url: str = Field("ftdi://ftdi:232h/1", min_length=1)
    mux_address: int = Field(112, ge=0, le=127)
    sensor_address: int = Field(41, ge=0, le=127)
    channels: List[int] = Field(default_factory=lambda: [6, 7])
    timing_budget_ms: int = Field(200, gt=0)
    read_timeout_s: float = Field(0.5, gt=0)
    samples: int = Field(1, ge=1, le=25)
    sample_interval_ms: int = Field(0, ge=0, le=1000)
    aggregation: Literal["median", "mean", "nearest", "farthest"] = "median"
    distance_mode: Optional[Literal[1, 2]] = None
    roi_width: Optional[int] = Field(default=None, ge=1, le=16)
    roi_height: Optional[int] = Field(default=None, ge=1, le=16)
    roi_center: Optional[int] = Field(default=None, ge=0, le=255)
    preferred_sensor_index: Optional[int] = Field(default=None, ge=0)

    @field_validator("channels")
    @classmethod
    def _validate_channels(cls, value: List[int]) -> List[int]:
        if len(value) == 0:
            raise ValueError("channels must contain at least one channel")

        if len(set(value)) != len(value):
            raise ValueError("channels must be unique")

        for channel in value:
            if channel < 0 or channel > 7:
                raise ValueError("channels must be integers in range 0..7")

        return value

    @model_validator(mode="after")
    def _validate_tof_selection(self) -> "IOBoxSizerToFConfig":
        if (self.roi_width is None) != (self.roi_height is None):
            raise ValueError("roi_width and roi_height must be configured together")

        if (
            self.preferred_sensor_index is not None
            and self.preferred_sensor_index >= len(self.channels)
        ):
            raise ValueError(
                "preferred_sensor_index must reference a configured channel"
            )

        return self


class IOBoxSizerDetectionConfig(BaseModel):
    mode: Literal["brightness", "rectangle", "difference", "circle"] = "brightness"
    roi_x: int = Field(320, ge=0)
    roi_y: int = Field(180, ge=0)
    roi_width: int = Field(640, gt=0)
    roi_height: int = Field(360, gt=0)
    diff_threshold: int = Field(15, ge=0, le=255)
    hsv_v_min: int = Field(170, ge=0, le=255)
    hsv_s_max: int = Field(55, ge=0, le=255)
    white_rgb_min: Tuple[int, int, int] = Field(default=(200, 200, 200))
    min_area_px: int = Field(500, gt=0)
    blank_frame_path: str = "data/iobox_sizer/blank_frame.png"
    contour_selection: Literal["largest", "center"] = "largest"

    @field_validator("white_rgb_min", mode="before")
    @classmethod
    def _validate_rgb_triplet(cls, value) -> Tuple[int, int, int]:
        if isinstance(value, (list, tuple)) is False or len(value) != 3:
            raise ValueError("white_rgb_min must be a 3-element list/tuple")

        r, g, b = _ints(value, "white_rgb_min")
        rgb = (r, g, b)
        if any(component < 0 or component > 255 for component in rgb):
            raise ValueError("white_rgb_min values must be in range 0..255")

        return rgb


class IOBoxSizerCalibrationConfig(BaseModel):
    tof_blank_mm: List[Optional[float]] = Field(default_factory=lambda: [None, None])
    mm_per_px_x: Optional[float] = Field(default=None, gt=0)
    mm_per_px_y: Optional[float] = Field(default=None, gt=0)
    apply_depth_compensation: bool = False


class IOBoxSizerHistoryConfig(BaseModel):
    save_debug_images: bool = False
    debug_image_dir: str = "data/iobox_sizer/captures"
    max_recent_results: int = Field(200, gt=0)


class IOBoxSizerConfig(BaseModel):
    enabled: bool = False
    observer_mode_enabled: bool = True
    measure_on_store: bool = True
    store_measurement_timeout_s: float = Field(2.0, gt=0)
    camera: IOBoxSizerCameraConfig = Field(default_factory=IOBoxSizerCameraConfig)
    tof: IOBoxSizerToFConfig = Field(default_factory=IOBoxSizerToFConfig)
    detection: IOBoxSizerDetectionConfig = Field(
        default_factory=IOBoxSizerDetectionConfig
    )
    calibration: IOBoxSizerCalibrationConfig = Field(
        default_factory=IOBoxSizerCalibrationConfig
    )
    history: IOBoxSizerHistoryConfig = Field(default_factory=IOBoxSizerHistoryConfig)


class GpioInterruptConfig(BaseModel):
    board: Literal["rpi"] = "rpi"
    pin: int = Field(..., ge=0)
    pull: Literal["up", "down", "off"] = "up"
    edge: Literal["rising", "falling", "both"] = "falling"
    debounce_ms: int = Field(default=0, ge=0)


class GpioExpanderConfig(BaseModel):
    name: str = Field(..., min_length=1)
    type: Literal["pca9535", "pcf8575"] = "pca9535"
    bus: int = Field(1, ge=0)
    address: int = Field(0x20, ge=0, le=0x7F)
    interrupt: Optional[GpioInterruptConfig] = None


class GpioPinConfig(BaseModel):
    board: Literal["rpi", "pca9535", "pcf8575"]
    pin: int = Field(..., ge=0)
    direction: Literal["input", "output"]
    expander: Optional[str] = None
    pull: Literal["up", "down", "off"] = "off"
    inverted: bool = False
    debounce_ms: int = Field(default=0, ge=0)
    initial: Optional[bool] = None
    shutdown: Optional[bool] = None
    required: bool = True

    @model_validator(mode="after")
    def _validate_pin(self) -> "GpioPinConfig":
        if self.board == "pca9535" and self.expander is None:
            raise ValueError("PCA9535 GPIO pins require expander")
        if self.board == "pcf8575" and self.expander is None:
            raise ValueError("PCF8575 GPIO pins require expander")
        if self.board == "rpi" and self.expander is not None:
            raise ValueError("Raspberry Pi GPIO pins cannot set expander")
        if self.direction == "input" and (
            self.initial is not None or self.shutdown is not None
        ):
            raise ValueError("GPIO inputs cannot set initial or shutdown")
        return self


def _default_gpio_expanders() -> List[GpioExpanderConfig]:
    shared_interrupt = GpioInterruptConfig(pin=4, pull="up", edge="falling")
    return [
        GpioExpanderConfig(
            name="pca9535_0", bus=1, address=0x20, interrupt=shared_interrupt
        ),
        GpioExpanderConfig(
            name="pca9535_1", bus=1, address=0x21, interrupt=shared_interrupt
        ),
    ]


def _rpi_input(
    pin: int,
    *,
    inverted: bool = True,
    debounce_ms: int = 0,
    pull: Literal["up", "down", "off"] = "up",
) -> GpioPinConfig:
    return GpioPinConfig(
        board="rpi",
        pin=pin,
        direction="input",
        pull=pull,
        inverted=inverted,
        debounce_ms=debounce_ms,
    )


def _pca9535_input(
    expander: str,
    pin: int,
    *,
    inverted: bool = True,
    debounce_ms: int = 0,
    pull: Literal["up", "down", "off"] = "off",
) -> GpioPinConfig:
    return GpioPinConfig(
        board="pca9535",
        expander=expander,
        pin=pin,
        direction="input",
        inverted=inverted,
        debounce_ms=debounce_ms,
        pull=pull,
    )


def _pca9535_output(
    expander: str,
    pin: int,
    *,
    initial: Optional[bool] = None,
    shutdown: Optional[bool] = None,
) -> GpioPinConfig:
    return GpioPinConfig(
        board="pca9535",
        expander=expander,
        pin=pin,
        direction="output",
        initial=initial,
        shutdown=shutdown,
    )


def _default_gpio_pins() -> dict[str, GpioPinConfig]:
    return {
        # PCA9535_0 (0x20) - X/Y axis limits and tool limits
        # X/Y end stops (x_lim_min/x_lim_max/y_lim_min/y_lim_max) and the
        # tool-head limits (r_lim_min/s_lim_min/z_lim_min) read engaged on a
        # high input on the current machines (measured on lb4a-6 and lb4a-9),
        # so they are not inverted; io_lim_min stays inverted (NPN). The
        # post-home limit check reads these pins.
        "x_lim_min": _pca9535_input("pca9535_0", 0, inverted=False),
        "x_lim_max": _pca9535_input("pca9535_0", 1, inverted=False),
        "x_lim_minunsafe": _pca9535_input("pca9535_0", 2),
        "x_lim_maxunsafe": _pca9535_input("pca9535_0", 3),
        "y_lim_min": _pca9535_input("pca9535_0", 4, inverted=False),
        "y_lim_max": _pca9535_input("pca9535_0", 5, inverted=False),
        "y_lim_minunsafe": _pca9535_input("pca9535_0", 6),
        "y_lim_maxunsafe": _pca9535_input("pca9535_0", 7),
        "r_lim_min": _pca9535_input("pca9535_0", 8, inverted=False),
        "s_lim_min": _pca9535_input("pca9535_0", 9, inverted=False),
        "z_lim_min": _pca9535_input("pca9535_0", 10, inverted=False),
        "tool_1": _pca9535_input("pca9535_0", 11),
        "tool_in1": _pca9535_input("pca9535_0", 12),
        "tool_out0": _pca9535_output("pca9535_0", 13),
        "tool_standby": _pca9535_output("pca9535_0", 14),
        "io_lim_min": _pca9535_input("pca9535_0", 15),
        # PCA9535_1 (0x21) - IO box, cabinet locks, estop, power
        "io_lim_max": _pca9535_input("pca9535_1", 0),
        "light_curtain": _pca9535_input("pca9535_1", 1, inverted=False, debounce_ms=50),
        # U9 FRIDGE_LIM_MIN/MAX (ctrl-v3.0 schematic), PNP photo-eyes. The N3 factory
        # table reads photo-eye limits 1=blocked; unconfirmed on a fridge switch.
        "fridge_lim_min": _pca9535_input("pca9535_1", 2, inverted=False),
        "fridge_lim_max": _pca9535_input("pca9535_1", 3, inverted=False),
        # PCB comparison sheet marks IO2 as an output; kept as input here to
        # preserve existing behavior. Tracked separately, not fixed here.
        "io_2": _pca9535_input("pca9535_1", 4),
        "io_standby": _pca9535_output("pca9535_1", 5),
        "cabinet_top_closed": _pca9535_input(
            "pca9535_1", 6, inverted=True, debounce_ms=50
        ),
        "cabinet_top_unlock": _pca9535_output(
            "pca9535_1", 7, initial=False, shutdown=False
        ),
        "cabinet_bot_closed": _pca9535_input(
            "pca9535_1", 8, inverted=True, debounce_ms=50
        ),
        "cabinet_bot_unlock": _pca9535_output(
            "pca9535_1", 9, initial=False, shutdown=False
        ),
        "estop": _pca9535_input("pca9535_1", 10, inverted=False, pull="off"),
        "sw_estop": _pca9535_output("pca9535_1", 11),
        # X and Y drive power, cut together.
        "pwr_out0": _pca9535_output("pca9535_1", 12),
        "pwr_out1": _pca9535_output("pca9535_1", 13),
        "pwr_out2": _pca9535_output("pca9535_1", 14),
        "pwr_out3": _pca9535_output("pca9535_1", 15),
        # Unrelated to the PCA9535 expanders - direct RPi GPIO, unchanged.
        "tool_2": _rpi_input(15),
        "tool_3": _rpi_input(14),
    }


def compare_gpio_pins_to_defaults(
    configured: Iterable[str],
) -> Tuple[List[str], List[str]]:
    """Pin names the defaults define but a config omits, and ones it adds.

    A config that declares robot.gpio.pins replaces the defaults outright, so a
    renamed or newly added default is silently absent on that machine.
    """
    names = set(configured)
    defaults = set(_default_gpio_pins())

    return sorted(defaults - names), sorted(names - defaults)


#: Pin names that existing config files still use. A config that declares
#: robot.gpio.pins replaces the defaults wholesale, so renaming a default is
#: invisible to those machines until the old key is translated here.
GPIO_PIN_ALIASES = {
    "power_control": "pwr_out0",
    "x_limit_min": "x_lim_min",
    "x_limit_max": "x_lim_max",
    "x_1": "x_lim_minunsafe",
    "x_2": "x_lim_maxunsafe",
    "y_limit_min": "y_lim_min",
    "y_limit_max": "y_lim_max",
    "y_1": "y_lim_minunsafe",
    "y_2": "y_lim_maxunsafe",
    "tool_limit_r": "r_lim_min",
    "tool_limit_s": "s_lim_min",
    "tool_limit_z": "z_lim_min",
    "io_limit_min": "io_lim_min",
    "io_limit_max": "io_lim_max",
    "io_in0": "fridge_lim_min",
    "io_1": "fridge_lim_max",
}


class GpioConfig(BaseModel):
    expanders: List[GpioExpanderConfig] = Field(default_factory=_default_gpio_expanders)
    pins: dict[str, GpioPinConfig] = Field(default_factory=_default_gpio_pins)

    @model_validator(mode="before")
    @classmethod
    def _apply_pin_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict) is False:
            return data

        pins = data.get("pins")
        if isinstance(pins, dict) is False:
            return data

        renamed: dict[str, Any] = {}
        for name, spec in pins.items():
            alias = GPIO_PIN_ALIASES.get(name)
            # An explicit modern key always wins over its legacy alias.
            if alias is not None and alias in pins:
                continue

            renamed[alias if alias is not None else name] = spec

        if renamed == pins:
            return data

        return {**data, "pins": renamed}


class EmergencyStopConfig(BaseModel):
    enabled: bool = True


class TelemetryConfig(BaseModel):
    """Debug data collection: the drive and grip records in data/motion_log and the extra drive
    and gripper reads that feed them. Off, the bus carries only the reads motion needs. Read once
    at startup."""

    enabled: bool = False


class CurtainConfig(BaseModel):
    enabled: bool = True
    poll_interval_s: float = Field(0.01, gt=0)
    door_open_threshold_mm: float = Field(5.0, ge=0)
    door_debounce_s: float = Field(0.0, ge=0)


class ScaleConfig(BaseModel):
    enabled: bool = True


class LaserConfig(BaseModel):
    enabled: bool = False
    device_id: int = Field(1, ge=0, le=255)
    read_function_code: int = Field(3, ge=3, le=4)
    register_address: int = Field(0, ge=0, le=65535)
    register_count: int = Field(2, ge=1, le=125)
    distance_register_index: int = Field(1, ge=0, le=124)
    # The W9308 reports absolute distance in 0.01mm counts in the low word (14000 at its 140mm
    # limit fits 16 bits; 0 means no return).
    distance_scale_mm: float = Field(0.01, gt=0)

    @model_validator(mode="after")
    def _validate_register_index(self) -> "LaserConfig":
        if self.read_function_code not in (3, 4):
            raise ValueError("read_function_code must be 3 or 4")

        if self.distance_register_index >= self.register_count:
            raise ValueError(
                "distance_register_index must be smaller than register_count"
            )

        return self


class RobotBus(BaseModel):
    motor: ModbusBusConfig
    scale: ModbusBusConfig
    laser: Optional[ModbusBusConfig] = None
    # Every cherry picker motor (the script ran it at 115200 baud, 8N1); required once
    # robot.cherry_picker is enabled. Never a port of the buses above: the cherry picker's Y (3)
    # and Z (4) share the stage and rotate ids. The default port is also the LB4A motor bus
    # default, so a robot keeping its motor bus there must move one before enabling.
    cherry_picker: Optional[ModbusBusConfig] = ModbusBusConfig(
        port="/dev/ttyACM0", baudrate=115200, parity="N", timeout=2.0, retry_delay_s=0.25
    )


class Parameters(BaseModel):
    IDLE_POSITION: TwoInt
    PICKUP_POSITION_L: TwoInt
    PICKUP_POSITION_H: TwoInt
    PICKUP_POSITION_MULTI_ITEM: TwoInt
    SCAN_POSITION: TwoInt
    STAGE_EXTENSION_IO_BOX: Union[int, float]
    STAGE_EXTENSION_IO_BOX_MULTI_ITEM: Union[int, float]
    STAGE_NUDGE: Union[int, float]
    STAGE_EXTENSION_SHELF_FRONT: Union[int, float]
    STAGE_EXTENSION_SHELF_BACK: Union[int, float]
    Z_EXTENSION_PICK: float
    Z_EXTENSION_PLACE: float
    Z_EXTENSION_IO: float
    Z_EXTENSION_IO_MULTI_ITEM: float
    Z_MOVE_RPM: int = Field(..., gt=0)
    Z_MOVE_ACCEL: int = Field(..., gt=0)
    STAGE_RETRACT_POSITION_MM: float = Field(default=3.0, ge=0)
    Z_RETRACT_POSITION_MM: float = Field(default=1.0, ge=0)
    ROTATION_STAGE_MAX_EXTENSION_MM: float = Field(default=5.0, ge=0)
    ROTATION_Z_MAX_EXTENSION_MM: float = Field(default=5.0, ge=0)
    ROTATION_FRONT: float
    ROTATION_BACK: float

    @model_validator(mode="after")
    def _validate_retract_clearance(self) -> "Parameters":
        if self.STAGE_RETRACT_POSITION_MM > self.ROTATION_STAGE_MAX_EXTENSION_MM:
            raise ValueError(
                "STAGE_RETRACT_POSITION_MM cannot exceed "
                "ROTATION_STAGE_MAX_EXTENSION_MM"
            )
        if self.Z_RETRACT_POSITION_MM > self.ROTATION_Z_MAX_EXTENSION_MM:
            raise ValueError(
                "Z_RETRACT_POSITION_MM cannot exceed ROTATION_Z_MAX_EXTENSION_MM"
            )
        return self

    @model_validator(mode="after")
    def _validate_pickup_positions(self) -> "Parameters":
        for name in (
            "PICKUP_POSITION_L",
            "PICKUP_POSITION_H",
            "PICKUP_POSITION_MULTI_ITEM",
        ):
            x, y = getattr(self, name)
            if x < 0 or y < 0:
                raise ValueError(f"{name} coordinates must be >= 0, got ({x}, {y})")
        # (0, 0) is an uncalibrated position, so ordering only binds two calibrated ones.
        if (
            self.PICKUP_POSITION_L != (0, 0)
            and self.PICKUP_POSITION_H != (0, 0)
            and self.PICKUP_POSITION_L[1] > self.PICKUP_POSITION_H[1]
        ):
            raise ValueError(
                f"PICKUP_POSITION_L[1] ({self.PICKUP_POSITION_L[1]}) cannot exceed "
                f"PICKUP_POSITION_H[1] ({self.PICKUP_POSITION_H[1]})"
            )
        return self

    @field_validator(
        "IDLE_POSITION",
        "PICKUP_POSITION_L",
        "PICKUP_POSITION_H",
        "PICKUP_POSITION_MULTI_ITEM",
        "SCAN_POSITION",
        mode="before",
    )
    @classmethod
    def _pairs_to_tuple(cls, v):
        a, b = _pair_len2(v, "position")
        x, y = _ints((a, b), "position")
        return x, y


# off: not run. shadow: logs what it would have stopped (`*_would_trip`) and moves on. enforce:
# stops the motion. A machine enforces an invariant only after its own shadow run came out clean.
InvariantMode = Literal["off", "shadow", "enforce"]


class Gripper(BaseModel):
    enabled: bool = Field(default=True)
    motor_id: MotorId = Field(default=MotorId.GRIPPER)
    control_reg: int = Field(default=0x03E8)
    status_reg: int = Field(default=0x07D0)
    # Picks and tray returns fail unless the gripper reports object contact. Machines
    # whose gripper never reports contact for a held cell turn the check off here.
    object_detection_enabled: bool = Field(default=True)
    # Preset 1 target, 0x00 fully open to 0xFF closed over 50mm (HEPG50). Contact is only reported
    # when the target lies >= ~6 counts past where the hole stops the fingers; lb4a-3's square 26mm
    # holes stop them at 34, two counts past the default. Must stay wider than safe-open (0xC0).
    open_position: int = Field(default=0x20, ge=0x00, lt=0xC0)
    # Preset 1 (open/grip) force, 0x01..0xFF (register 0x03EC). 0x30 (~19%) held 5 kg with zero slip
    # and steady current on lb4a-3 (2026-12-02) while cutting finger-bolt prying load vs 0x80.
    grip_force: int = Field(default=0x30, ge=0x01, le=0xFF)
    # Watches the gripper at 10 Hz while it carries a confirmed tray and stops the tool if it
    # loses it. Needs object_detection_enabled; off by default, it adds traffic on the motor bus.
    carry_guard: InvariantMode = Field(default="off")


class MotionInvariants(BaseModel):
    """Checks on physical state the code did not command. Each starts in shadow (log only) until a
    cycle test on that machine shows it quiet; its threshold comes from the same logs."""

    # An idle axis found off its last position at the start of a move, or a parked axis (X, stage,
    # Z) moved across the IO box transfer. Costs one position read per move start.
    position_continuity: InvariantMode = Field(default="shadow")
    position_jump_mm: float = Field(default=2.0, gt=0)
    # Supervision reads that stop answering while an axis moves. Shadow logs reads slower than
    # the bound; enforce bounds them and stops every axis after consecutive misses.
    bus_liveness: InvariantMode = Field(default="shadow")
    bus_read_timeout_s: float = Field(default=0.2, gt=0, le=2.0)
    bus_max_missed_reads: int = Field(default=3, ge=1)
    # The IO door leaving its open position while the tool is in the IO box.
    io_door_position: InvariantMode = Field(default="shadow")
    io_door_tolerance_mm: float = Field(default=2.0, gt=0)
    # A retrieve's fresh, fail-closed IO box check after the door opens and before the extend.
    io_box_clear_before_extend: InvariantMode = Field(default="shadow")
    io_box_settle_timeout_s: float = Field(default=3.0, gt=0)
    # The scale reading empty after a store's transfer and occupied after a retrieve's.
    io_box_outcome: InvariantMode = Field(default="shadow")


class TrayClearCheck(BaseModel):
    """Tool camera check after every shelf place that the tray stayed on its shelf: the front edge
    of the empty tool platform must run unbroken across the bottom of the frame. Read live by the
    API at each check, so changes apply without a restart. Geometry is in fractions of the frame.
    `edge_rows`/`edge_contrast` are learned from the first post-place frames when empty (or for
    another `bins`), or come from POST /api/calibration/tray-clear/calibrate; until then the
    check judges nothing."""

    # shadow logs and saves frames; enforce stops the robot with `tray_left_on_tool`. A frame
    # that cannot be read or scored never stops it.
    mode: InvariantMode = Field(default="off")
    edge_rows: list[float] = Field(default_factory=list)
    edge_contrast: list[float] = Field(default_factory=list)
    # Also require the shelf's front lip to run unbroken: a tray standing proud of its cell hangs
    # over it without reaching the platform. Its rows and strengths are learned like the edge's.
    # Its own mode, capped by `mode`: shadow logs a lip trip without stopping the robot.
    shelf_lip_check: InvariantMode = Field(default="shadow")
    lip_top_rows: list[float] = Field(default_factory=list)
    lip_top_contrast: list[float] = Field(default_factory=list)
    lip_bottom_rows: list[float] = Field(default_factory=list)
    lip_bottom_contrast: list[float] = Field(default_factory=list)
    # The tool rotation poses the edge and lip were learned at: turning the tool moves both in the
    # picture, so a different pose relearns them.
    learned_pose: dict[str, float] = Field(default_factory=dict)
    # Platform bins each cell's own background hides (a shelf peg standing behind the edge), noted
    # on its first clear place and left out of its later ones. Keyed by the place coordinate.
    cell_weak_bins: dict[str, list[int]] = Field(default_factory=dict)
    roi_x0: float = Field(default=0.27, ge=0, lt=1)
    roi_x1: float = Field(default=0.76, gt=0, le=1)
    bins: int = Field(default=24, ge=4, le=128)
    edge_row_tolerance: float = Field(default=0.008, gt=0, le=0.05)
    min_contrast: float = Field(default=10.0, gt=0)
    relative_contrast: float = Field(default=0.45, ge=0, le=1)
    calibrated_contrast_fraction: float = Field(default=0.3, ge=0, le=1)
    min_coverage: float = Field(default=0.85, ge=0, le=1)
    max_gap: float = Field(default=0.125, ge=0, le=1)
    # Frames arrive after the camera's encode and network latency; the first frame judged is the
    # first one received this long after the retract finished.
    settle_s: float = Field(default=0.6, ge=0.25, le=5.0)
    frame_timeout_s: float = Field(default=2.0, gt=0, le=10.0)
    # A blocked frame is judged again this much later; only two blocked frames stop the robot.
    confirm_delay_s: float = Field(default=0.4, gt=0, le=5.0)
    save_frames: Literal["off", "trips", "all"] = Field(default="all")
    max_saved_frames: int = Field(default=300, ge=0)

    @model_validator(mode="after")
    def _validate_roi(self) -> "TrayClearCheck":
        if self.roi_x1 <= self.roi_x0:
            raise ValueError("roi_x1 must be greater than roi_x0")
        return self


class Tool(BaseModel):
    parameters: Parameters
    motors: Motors
    poe_camera: PoeCamera = Field(default_factory=PoeCamera)
    gripper: Gripper = Field(default_factory=Gripper)
    motion_invariants: MotionInvariants = Field(default_factory=MotionInvariants)
    tray_clear_check: TrayClearCheck = Field(default_factory=TrayClearCheck)
    laser: LaserConfig = Field(default_factory=LaserConfig)  # type: ignore[arg-type]
    # After a shelf place, start the stage down only once z has withdrawn this far from the cell;
    # 0 starts both at once. An A/B test of whether the stage dropping 5 mm while z is out only
    # 2.6 mm drags the tray out of its cell (lb4a-9 pull-outs, 2026-12-13).
    place_retract_stage_hold_mm: float = Field(default=0.0, ge=0, le=50)

    @model_validator(mode="after")
    def _validate_pickup_positions_within_motor_limits(self) -> "Tool":
        for motor_name, coord_idx in ((MotorName.X_AXIS, 0), (MotorName.Y_AXIS, 1)):
            try:
                motor = self.motors.by_name(motor_name)
            except KeyError:
                continue
            for param_name in (
                "PICKUP_POSITION_L",
                "PICKUP_POSITION_H",
                "PICKUP_POSITION_MULTI_ITEM",
            ):
                pos = getattr(self.parameters, param_name)
                if pos == (0, 0):
                    continue
                coord = pos[coord_idx]
                if coord < motor.lower_lim or coord > motor.lim:
                    raise ValueError(
                        f"{param_name}[{coord_idx}] ({coord}) must be within {motor_name} travel "
                        f"[{motor.lower_lim}, {motor.lim}]"
                    )
        return self


class IOBlock(BaseModel):
    motors: Motors
    usb_camera: Optional[UsbCamera] = None
    curtain: CurtainConfig = Field(default_factory=CurtainConfig)  # type: ignore[arg-type]
    scale: ScaleConfig = Field(default_factory=ScaleConfig)  # type: ignore[arg-type]
    sizer: IOBoxSizerConfig = Field(default_factory=IOBoxSizerConfig)

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_curtain(cls, value):
        if (
            isinstance(value, dict)
            and "curtain" not in value
            and "curtain_enabled" in value
        ):
            data = dict(value)
            data["curtain"] = {"enabled": data.pop("curtain_enabled")}
            return data
        return value


class GridConfig(BaseModel):
    path: str = Field(..., min_length=1)
    scan: LaserScanConfig = Field(default_factory=LaserScanConfig)  # type: ignore[arg-type]

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy(cls, value):
        if isinstance(value, str):
            return {"path": value}

        if isinstance(value, dict):
            coerced = value.copy()

            if "storage" in coerced and "path" not in coerced:
                coerced["path"] = coerced.pop("storage")

            if "file" in coerced and "path" not in coerced:
                coerced["path"] = coerced.pop("file")

            return coerced

        return value


class Robot(BaseModel):
    tool: Tool
    grid: GridConfig
    io: IOBlock
    bus: Optional[RobotBus] = None
    gpio: Optional[GpioConfig] = None
    emergency_stop: EmergencyStopConfig = Field(default_factory=EmergencyStopConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    cherry_picker: CherryPickerConfig = Field(default_factory=CherryPickerConfig)

    @model_validator(mode="after")
    def _validate_cherry_picker_bus(self) -> Robot:
        """Refuse an enabled cherry picker without robot.bus.cherry_picker, or with it on a port
        this robot may open for its motor, scale or laser bus: the ids clash with the LB4A's,
        so on a shared bus one command would reach two drives."""
        if not self.cherry_picker.enabled:
            return self
        cherry_picker_bus = self.bus.cherry_picker if self.bus is not None else None
        if cherry_picker_bus is None:
            raise ValueError("an enabled cherry picker needs robot.bus.cherry_picker configured")
        opened = {
            "motor": (True, MOTOR_PORT_CANDIDATES),
            "scale": (self.io.scale.enabled, SCALE_PORT_CANDIDATES),
            "laser": (self.tool.laser.enabled, LASER_PORT_CANDIDATES),
        }
        ports: dict[str, list[str]] = {}
        for name, (in_use, defaults) in opened.items():
            if not in_use:
                continue
            bus = getattr(self.bus, name, None) if self.bus is not None else None
            # As Robot._prepare_bus_settings resolves them: a default port keeps its fallbacks.
            if bus is None:
                ports[name] = list(defaults)
            elif bus.port in defaults:
                ports[name] = [bus.port, *defaults]
            else:
                ports[name] = [bus.port]
        for name, candidates in ports.items():
            if cherry_picker_bus.port in candidates:
                raise ValueError(
                    f"the cherry picker bus cannot use the {name} bus port {cherry_picker_bus.port}"
                )
        return self

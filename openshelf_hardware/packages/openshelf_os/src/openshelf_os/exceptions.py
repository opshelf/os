"""OpenShelf OS Exception Classes"""

# Failure codes shared by the worker event payload, the crash status the operator UI reads, and
# the tray workflow recovery rules. Each one tells the operator where to look for the tray.
GRIP_PICK_FAILED_CODE = "grip_pick_failed"
GRIP_DROPPED_CODE = "grip_dropped"
GRIP_IO_BOX_FAILED_CODE = "grip_io_box_failed"
# The gripper still touched the tray after a release, so the tool stopped instead of withdrawing.
GRIP_RELEASE_FAILED_CODE = "grip_release_failed"
# The tool camera still saw a tray on the tool platform after a shelf place and retract.
TRAY_LEFT_ON_TOOL_CODE = "tray_left_on_tool"


class OpenshelfError(Exception):
    """Base exception for all OpenShelf OS errors."""
    pass

class MotorError(OpenshelfError):
    """Exception raised for motor-related errors."""
    pass

class MotorBusLostError(OpenshelfError):
    """No drive answers on the motor bus after it was used at another baud rate."""

class ConfigError(OpenshelfError):
    """Exception raised for configuration-related errors."""
    pass

class ToolError(OpenshelfError):
    """Exception raised for tool-related errors."""
    pass


class TrayOnToolError(OpenshelfError):
    """Refused before moving: the tool may hold a tray, so opening the fingers or withdrawing
    could drop or drag it. Not a fault; the operator takes the tray off and releases by hand."""


class FridgeSafetyError(OpenshelfError):
    """Door motion rejected because the tool position is not known to be safe."""
    pass

class GripperError(ToolError):
    """Exception raised for gripper-related errors."""
    pass


class GripVerificationError(GripperError):
    """Gripper object feedback did not confirm the expected object during a pick or return.

    The gantry never loses position on this fault, so only the tool motors need homing, plus
    the IO box door when the tray was in the IO box.
    failure_code says where the tray was last held, which decides whether the command can be
    cancelled with inventory untouched and what the operator is asked to confirm.
    """

    def __init__(self, message: str, *, failure_code: str = GRIP_DROPPED_CODE) -> None:
        super().__init__(message)
        self.failure_code = failure_code

class MovementError(ToolError):
    """Exception raised for movement-related errors."""
    pass


class RotationClearanceError(MovementError):
    """The rotation guard refused to rotate; it raises before any axis moves."""


class YAxisClearanceError(MovementError):
    """The y-axis guard refused to move or home Y with the stage or Z extended, unhomed or unread;
    it raises before Y moves (or, on a safety resume, with Y stopped and its position kept)."""

class MotionInvariantError(ToolError):
    """A physical state that must hold while the tool moves did not: the moving axes stopped.

    `code` is the fault code; `axes` lists only the axes whose position is no longer trusted (a
    commanded stop keeps the frame); `samples` are the readings that tripped it, for the log.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        axes: tuple[str, ...] = (),
        samples: tuple[object, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.axes = tuple(axes)
        self.samples = tuple(samples)


class IOBoxError(OpenshelfError):
    """Exception raised for IO box-related errors."""
    pass


class IOBoxNotClearError(IOBoxError):
    """A retrieve found the IO box occupied after the door opened and before the tool went in. Nothing unexpected moved: the tray went back to its shelf."""


class IOBoxUnreadableError(IOBoxNotClearError):
    """A retrieve could not read the IO box scale after the door opened, so the tray went back to
    its shelf rather than risk the transfer into an occupied box."""


class IODoorClearanceError(IOBoxError):
    """The IO door refused to move or home: stage or Z was not verified retracted, so the door
    could close onto the tool. Raised before the door moves."""


class OperationTimeoutError(OpenshelfError):
    """Exception raised when an operation exceeds its timeout."""
    pass


class MotorWaitTimeoutError(OperationTimeoutError):
    """Exception raised when motor wait operation times out."""
    pass

"""Exceptions raised by the cherry picker."""

from openshelf_os.cherry_picker.models import RefusalCode
from openshelf_os.exceptions import MovementError


class CherryPickerRefusal(MovementError):
    """A motion refused before anything moved. `code` says why; the message is for logs."""

    def __init__(self, code: RefusalCode, message: str) -> None:
        """Keep `code` alongside the log message."""
        super().__init__(message)
        self.code = code

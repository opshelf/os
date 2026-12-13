"""Durable "a tray may be on the tool" latch.

After a power cut the gripper is unactivated and cannot read whether it holds a tray, and activating
it on one teaches a wrong finger travel (lb4a-9). The tool sets the latch before its fingers close on a
tray and clears it once the tool is proven empty, so startup can treat a set latch as a possible tray.
The file is not mode-suffixed: the tray is physical, whichever mode the API runs in.
"""

from __future__ import annotations

import json
from pathlib import Path

from openshelf_os.config.file_io import write_json_file_atomically
from openshelf_os.runtime_state import RuntimeStatePaths
from openshelf_os_server.core.logging_config import get_logger

logger = get_logger(__name__)

_written: bool | None = None


def latch_path() -> Path:
    return RuntimeStatePaths.current().data_dir / "tray_on_tool.json"


def read() -> bool:
    """A missing file means no tray (a fresh install); an unreadable one may hide a set latch."""
    global _written
    try:
        value = (
            json.loads(latch_path().read_text(encoding="utf-8"))["may_hold_tray"]
            is True
        )
    except FileNotFoundError:
        value = False
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning("tray latch unreadable, so a tray may be on the tool: %s", e)
        value = True
    _written = value
    return value


def write(value: bool) -> None:
    """Never raises: a grip must not fail over the disk, at the cost of that write's durability."""
    global _written
    if value is _written:
        return
    try:
        write_json_file_atomically(latch_path(), {"may_hold_tray": value})
    except (OSError, ValueError) as e:
        logger.error("tray latch write (%s) failed: %s", value, e, exc_info=e)
        return
    _written = value

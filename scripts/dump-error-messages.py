"""Write dev_ui/tests/fixtures/error-messages.json from the backend error registry.

Run from openshelf_hardware: ``uv run python ../scripts/dump-error-messages.py``.
The fixture is checked in so dev_ui's suite fails when a code or sentence appears on one
side without the other; regenerate it whenever CODE_MESSAGES or FAULT_MESSAGES changes.
"""
import json
import pathlib

from openshelf_os_server.errors import CODE_MESSAGES

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "dev_ui" / "tests" / "fixtures" / "error-messages.json"

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(
    json.dumps(dict(sorted(CODE_MESSAGES.items())), ensure_ascii=False, indent="\t") + "\n",
    encoding="utf-8",
)
print(f"wrote {len(CODE_MESSAGES)} codes to {OUT.relative_to(ROOT)}")

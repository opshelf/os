#!/usr/bin/env python3
"""Give lb5-1 its second tool-head laser: robot.tool.laser_tray on Modbus unit 10.

Run on the machine, from openshelf_hardware, with the environment the service uses:

    uv run --no-sync python ../scripts/enable_lb5_1_tray_laser.py [--dry-run]

It copies robot.tool.laser (same drive, same registers), switches it on at unit 10, runs the
checks the config editor and the next boot run, and writes through the config store, which keeps
a timestamped backup of the file it prints. Restart afterwards so the laser is initialized:
./scripts/stop and ./scripts/start -d -h. Idempotent: an already-matching block writes nothing.

The lb5-1 experiment only (branch lb5-1-second-laser, never merged). The tray laser rides the
calibration laser bus, so robot.bus.laser must exist; nothing changes on any other machine.
"""

import argparse
import copy
import os

if __name__ == "__main__":
    # This is an offline config operation; disable the package import-time telemetry.
    os.environ.setdefault("SENTRY_DSN_HARDWARE", "")
    from openshelf_os.config.store import ConfigValidationError
    from openshelf_os_server.settings import get_config_store, replace_root_config

    parser = argparse.ArgumentParser(description="Enable robot.tool.laser_tray at Modbus unit 10.")
    parser.add_argument("--dry-run", action="store_true", help="print the block, write nothing")
    args = parser.parse_args()

    store = get_config_store()
    document = store.document()
    tool = document.data.get("robot", {}).get("tool", {})
    calibration = tool.get("laser") or {}
    if calibration.get("enabled") is not True:
        raise SystemExit("robot.tool.laser is not enabled here; the tray laser rides that bus")

    tray = copy.deepcopy(calibration)
    tray["enabled"] = True
    tray["device_id"] = 10
    current = tool.get("laser_tray")

    print(store.path)
    print(f"  robot.tool.laser_tray was {current}")
    print(f"  robot.tool.laser_tray now {tray}")
    if current == tray:
        print("already configured; nothing written")
        raise SystemExit(0)
    if args.dry_run:
        print("--dry-run: nothing written")
        raise SystemExit(0)

    document.data["robot"]["tool"]["laser_tray"] = tray
    try:
        store.validate(document.data)
    except ConfigValidationError as exc:
        raise SystemExit(f"refused, config invalid: {exc}") from exc

    replace_root_config(document.data, expected_revision=document.revision)
    print("written; restart so the tray laser initializes: ./scripts/stop and ./scripts/start -d -h")


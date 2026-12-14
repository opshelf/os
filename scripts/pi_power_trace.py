#!/usr/bin/env python3
"""Trace the Raspberry Pi 5's supply voltage and power to disk so a brown-out or hard power cut
leaves a record of what the supply did up to the moment it went.

Runs on the device host, not in the API container: the container has no vcgencmd, and the API is
down or restarting in exactly the windows the trace has to cover (two of three lb4a-9 crashes,
2026-12). Stdlib only, so it runs against whatever os checkout the device has. Needs root (or the
video group) for /dev/vcio.

    sudo python3 scripts/pi_power_trace.py                       # until stopped
    sudo python3 scripts/pi_power_trace.py --duration 600 --stdout

What it measures, and what it cannot:
  - EXT5V_V, the Pi's 5 V input, sampled at ~200 Hz through the firmware mailbox (no fork per
    sample; ~0.03 s CPU per second of trace) and written as min/avg/max per window (default
    100 ms). This is the brown-out signal. The Pi 5 flags under-voltage near 4.63 V; --dip-v
    (default 4.75 V) logs every sample below it.
  - The Pi fan's speed (rpm) and drive level, once a second with the rails.
  - Every PMIC rail's voltage and current (default once a second) and their product summed as
    pi_w: the Pi board's own power (SoC, RAM, 3V3/1V8 rails). It does NOT include USB devices
    (cameras, scanner, USB ethernet), the fan or HATs: nothing on a Pi 5 measures those, and
    neither the drives nor anything else on the robot measures per-load current. Attributing
    draw to a load needs a shunt/INA-style sensor on that rail; this trace gives the supply's
    response and the Pi's share.
  - get_throttled (under-voltage/throttle bits, now and since boot) and the kernel's live
    under-voltage alarm (hwmon rpi_volt in0_lcrit_alarm), checked every window.
  - USB devices (every --usb-s, default 2 s): each device's declared maximum draw (bMaxPower)
    and the total, written whenever a device appears or disappears. A declared budget, not a
    measurement; a device dropping off and coming back is itself a brown-out symptom.
  - At start: the supply the Pi negotiated (max_current, USB-PD objects), the USB current
    override, over-current flags, the reset cause (get_rsts, power_reset), and the last record
    the previous boot wrote, so each boot reports how and when the last one ended.

The API's motion log (data/motion_log, on with robot.telemetry) records every move on the same
`mono` clock, so its samples line up against this trace.

Output: JSONL in --out-dir, one file per hour (power-YYYYMMDDTHH-<boot8>.jsonl), fsynced at least
every --fsync-s (default 1 s) so a hard cut loses at most that much. Files older than --keep-hours
are pruned. Record kinds: start, previous_boot, window, rails, usb, event, stop. Every record carries
wall time `t` (UTC ISO) and `mono` (CLOCK_MONOTONIC, the same clock the API's time.monotonic()
uses), so it lines up with the API's logs.

--stdout also writes every record to stdout: pipe it through the provision repo's `remote` helper
to keep a copy off the device, which survives even when the SD card's last second does not.
"""

from __future__ import annotations

import argparse
import array
import datetime as dt
import fcntl
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

DEFAULT_OUT_DIRS = (
    "/opt/opshelf/repos/openshelf_os/openshelf_hardware/data/power_trace",
    "./power_trace",
)
VCIO_DEVICE = "/dev/vcio"
GENCMD_TAG = 0x00030080
GENCMD_MAX_STRING = 1024
MBOX_REQUEST_SUCCESS = 0x80000000
# _IOWR(100, 0, char *): the size field is the userland pointer size.
IOCTL_MBOX_PROPERTY = (3 << 30) | (struct.calcsize("P") << 16) | (100 << 8)
DT_POWER_DIR = Path("/proc/device-tree/chosen/power")
THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")
USB_DEVICES_DIR = Path("/sys/bus/usb/devices")

THROTTLED_BITS = {
    0: "undervoltage_now",
    1: "freq_capped_now",
    2: "throttled_now",
    3: "soft_temp_limit_now",
    16: "undervoltage_occurred",
    17: "freq_capped_occurred",
    18: "throttled_occurred",
    19: "soft_temp_limit_occurred",
}
ADC_LINE = re.compile(r"(\S+)\s+(volt|current)\(\d+\)=(-?[\d.]+)[VA]")


# --------------------------------------------------------------------------- #
#  Firmware access
# --------------------------------------------------------------------------- #


class Gencmd:
    """vcgencmd's mailbox call made in-process (no fork per sample); falls back to the binary."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self.transport = "vcgencmd"
        try:
            self._fd = os.open(VCIO_DEVICE, os.O_RDONLY)
            self._mailbox("get_throttled")
            self.transport = "mailbox"
        except OSError:
            if self._fd is not None:
                os.close(self._fd)
            self._fd = None

    def __call__(self, command: str) -> str:
        if self._fd is not None:
            return self._mailbox(command)
        out = subprocess.run(
            ["vcgencmd", *command.split()],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        return out.stdout.strip()

    def _mailbox(self, command: str) -> str:
        encoded = command.encode() + b"\0"
        if len(encoded) >= GENCMD_MAX_STRING:
            raise ValueError("gencmd command too long")
        words = 6 + GENCMD_MAX_STRING // 4 + 1
        header = array.array("I", [words * 4, 0, GENCMD_TAG, GENCMD_MAX_STRING, 0, 0])
        buf = bytearray(words * 4)
        buf[: len(header) * 4] = header.tobytes()
        buf[24 : 24 + len(encoded)] = encoded
        fcntl.ioctl(self._fd, IOCTL_MBOX_PROPERTY, buf, True)
        # size, request status, tag, buffer size, response size, gencmd result, then the text.
        _, status, _, _, _, response = struct.unpack_from("6I", buf, 0)
        if status != MBOX_REQUEST_SUCCESS:
            raise OSError(f"mailbox request failed: 0x{status:08x}")
        if response != 0:
            raise OSError(f"gencmd '{command}' returned {response}")
        return (
            bytes(buf[24 : 24 + GENCMD_MAX_STRING]).split(b"\0", 1)[0].decode().strip()
        )

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def parse_adc(text: str) -> dict[str, float]:
    return {m.group(1): float(m.group(3)) for m in ADC_LINE.finditer(text)}


def parse_throttled(text: str) -> int:
    return int(text.split("=", 1)[1], 16)


def decode_throttled(value: int) -> list[str]:
    return [name for bit, name in THROTTLED_BITS.items() if value & (1 << bit)]


def find_hwmon(name: str) -> Path | None:
    for hwmon in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            if (hwmon / "name").read_text().strip() == name:
                return hwmon
        except OSError:
            continue
    return None


def find_uv_alarm_path() -> Path | None:
    hwmon = find_hwmon("rpi_volt")
    path = None if hwmon is None else hwmon / "in0_lcrit_alarm"
    return path if path is not None and path.exists() else None


def read_fan(fan_hwmon: Path | None) -> dict[str, Any]:
    """The Pi fan (pwmfan): speed in rpm and drive level, 0-255 PWM and as a percentage. The fan
    draws from the Pi's 5 V; a stalled or slowing fan at a high drive level is a symptom too."""
    if fan_hwmon is None:
        return {}
    pwm = read_int_file(fan_hwmon / "pwm1")
    return {
        "fan_rpm": read_int_file(fan_hwmon / "fan1_input"),
        "fan_pwm": pwm,
        "fan_pct": None if pwm is None else round(pwm * 100 / 255),
    }


def read_int_file(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def read_dt_u32(name: str) -> int | None:
    try:
        raw = (DT_POWER_DIR / name).read_bytes()
    except OSError:
        return None
    return int.from_bytes(raw[:4], "big") if len(raw) >= 4 else None


def read_dt_words(name: str) -> list[str] | None:
    try:
        raw = (DT_POWER_DIR / name).read_bytes()
    except OSError:
        return None
    return [
        f"0x{int.from_bytes(raw[i : i + 4], 'big'):08x}"
        for i in range(0, len(raw) - 3, 4)
    ]


def usb_devices() -> dict[str, dict[str, Any]]:
    """Attached USB devices (not root hubs) by sysfs port path, with their declared max draw."""
    devices: dict[str, dict[str, Any]] = {}
    for path in USB_DEVICES_DIR.glob("*"):
        name = path.name
        if ":" in name or name.startswith("usb"):
            continue  # interfaces and root hubs
        try:
            vid = (path / "idVendor").read_text().strip()
            pid = (path / "idProduct").read_text().strip()
            max_power = (path / "bMaxPower").read_text().strip()
        except OSError:
            continue
        product = _read_text(path / "product")
        match = re.match(r"(\d+)", max_power)
        devices[name] = {
            "id": f"{vid}:{pid}",
            "product": product,
            "max_ma": int(match.group(1)) if match else None,
            "speed": _read_text(path / "speed"),
        }
    return devices


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def rail_power_w(adc: dict[str, float]) -> float:
    total = 0.0
    for name, amps in adc.items():
        if not name.endswith("_A"):
            continue
        volts = adc.get(name[:-2] + "_V")
        if volts is not None:
            total += volts * amps
    return round(total, 3)


# --------------------------------------------------------------------------- #
#  Output
# --------------------------------------------------------------------------- #


def now_fields() -> dict[str, Any]:
    return {
        "t": dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds"),
        "mono": round(time.monotonic(), 4),
    }


class TraceWriter:
    """Hourly JSONL files, fsynced on a timer and on every event, pruned past keep_hours."""

    def __init__(
        self,
        out_dir: Path,
        boot: str,
        fsync_s: float,
        keep_hours: float,
        echo: TextIO | None,
    ) -> None:
        self._dir = out_dir
        self._boot8 = boot.replace("-", "")[:8]
        self._fsync_s = fsync_s
        self._keep_s = keep_hours * 3600
        self._echo = echo
        self._file: TextIO | None = None
        self._hour: str | None = None
        self._last_sync = time.monotonic()
        self._dir.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, record: dict[str, Any], *, sync: bool = False) -> None:
        line = json.dumps({"kind": kind, **record}, separators=(",", ":"))
        self._target().write(line + "\n")
        if self._echo is not None:
            self._echo.write(line + "\n")
            self._echo.flush()
        if sync or time.monotonic() - self._last_sync >= self._fsync_s:
            self.sync()

    def sync(self) -> None:
        if self._file is None:
            return
        self._file.flush()
        os.fsync(self._file.fileno())
        self._last_sync = time.monotonic()

    def close(self) -> None:
        if self._file is not None:
            self.sync()
            self._file.close()
            self._file = None

    def _target(self) -> TextIO:
        hour = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H")
        if self._file is None or hour != self._hour:
            self.close()
            self._hour = hour
            path = self._dir / f"power-{hour}-{self._boot8}.jsonl"
            # Held open for the hour and closed on rotation; not a with-block.
            self._file = open(path, "a", encoding="utf-8")  # noqa: SIM115
            self._prune()
        return self._file

    def _prune(self) -> None:
        cutoff = time.time() - self._keep_s
        for old in self._dir.glob("power-*.jsonl"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                continue


def previous_boot_tail(out_dir: Path, current_boot8: str) -> dict[str, Any] | None:
    """The last complete record a previous boot wrote: where its trace stopped."""
    candidates = [
        p for p in out_dir.glob("power-*.jsonl") if not p.stem.endswith(current_boot8)
    ]
    for path in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 65536))
                lines = f.read().splitlines()
        except OSError:
            continue
        last_window = None
        last_record = None
        for raw in reversed(lines):
            try:
                record = json.loads(raw)
            except ValueError:
                continue  # torn final line from the cut
            last_record = last_record or record
            if record.get("kind") == "window":
                last_window = record
                break
        if last_record is not None:
            return {
                "file": path.name,
                "last_record": last_record,
                "last_window": last_window,
                "ended_cleanly": last_record.get("kind") == "stop",
            }
    return None


# --------------------------------------------------------------------------- #
#  Sampling
# --------------------------------------------------------------------------- #


class Window:
    def __init__(self) -> None:
        self.n = 0
        self.vmin = float("inf")
        self.vmax = float("-inf")
        self.vsum = 0.0
        self.errors = 0

    def add(self, volts: float) -> None:
        self.n += 1
        self.vsum += volts
        self.vmin = min(self.vmin, volts)
        self.vmax = max(self.vmax, volts)


def run(args: argparse.Namespace) -> int:
    gencmd = Gencmd()
    boot = boot_id()
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir()
    writer = TraceWriter(
        out_dir,
        boot,
        args.fsync_s,
        args.keep_hours,
        sys.stdout if args.stdout else None,
    )
    uv_path = find_uv_alarm_path()
    fan_hwmon = find_hwmon("pwmfan")

    stopping = {"reason": None}

    def _stop(signum: int, _frame: Any) -> None:
        stopping["reason"] = signal.Signals(signum).name

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    previous = previous_boot_tail(out_dir, boot.replace("-", "")[:8])
    writer.write(
        "start", {**now_fields(), **_start_info(gencmd, boot, uv_path, args)}, sync=True
    )
    if previous is not None:
        writer.write("previous_boot", {**now_fields(), **previous}, sync=True)

    read_ext5v = _ext5v_reader(gencmd)
    last_throttled: int | None = None
    window = Window()
    window_end = time.monotonic() + args.window_s
    next_rails = time.monotonic()
    next_usb = time.monotonic()
    last_usb: dict[str, dict[str, Any]] | None = None
    deadline = time.monotonic() + args.duration if args.duration else None

    while stopping["reason"] is None:
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            stopping["reason"] = "duration"
            break

        try:
            volts = read_ext5v()
            window.add(volts)
            if volts < args.dip_v:
                writer.write(
                    "event",
                    {
                        **now_fields(),
                        "event": "ext5v_dip",
                        "ext5v": volts,
                        "threshold": args.dip_v,
                    },
                    sync=True,
                )
        except (OSError, ValueError, subprocess.SubprocessError, KeyError) as exc:
            window.errors += 1
            if window.errors == 1:
                writer.write(
                    "event", {**now_fields(), "event": "read_error", "error": str(exc)}
                )

        now = time.monotonic()
        if now >= window_end:
            throttled = _safe(lambda: parse_throttled(gencmd("get_throttled")))
            uv_alarm = read_int_file(uv_path) if uv_path is not None else None
            record: dict[str, Any] = {**now_fields(), "n": window.n}
            if window.n:
                record.update(
                    ext5v_min=round(window.vmin, 4),
                    ext5v_avg=round(window.vsum / window.n, 4),
                    ext5v_max=round(window.vmax, 4),
                )
            record.update(
                throttled=None if throttled is None else f"0x{throttled:x}",
                uv_alarm=uv_alarm,
            )
            if window.errors:
                record["errors"] = window.errors
            writer.write("window", record)

            if last_throttled is None:
                last_throttled = (
                    throttled  # the start record already carries the first value
                )
            elif throttled is not None and throttled != last_throttled:
                writer.write(
                    "event",
                    {
                        **now_fields(),
                        "event": "throttled_changed",
                        "throttled": f"0x{throttled:x}",
                        "previous": f"0x{last_throttled:x}",
                        "flags": decode_throttled(throttled),
                    },
                    sync=True,
                )
                last_throttled = throttled
            if uv_alarm:
                writer.write(
                    "event", {**now_fields(), "event": "kernel_uv_alarm"}, sync=True
                )

            window = Window()
            window_end = now + args.window_s

        if now >= next_rails:
            adc = _safe(lambda: parse_adc(gencmd("pmic_read_adc")))
            if adc:
                writer.write(
                    "rails",
                    {
                        **now_fields(),
                        "pi_w": rail_power_w(adc),
                        "temp_c": _temp_c(),
                        **read_fan(fan_hwmon),
                        "load1": round(os.getloadavg()[0], 2),
                        "adc": adc,
                    },
                )
            next_rails = now + args.rails_s

        if now >= next_usb:
            devices = _safe(usb_devices)
            if devices is not None and devices != last_usb:
                _write_usb(writer, devices, last_usb)
                last_usb = devices
            next_usb = now + args.usb_s

        if args.sample_interval_s > 0:
            time.sleep(args.sample_interval_s)

    writer.write("stop", {**now_fields(), "reason": stopping["reason"]}, sync=True)
    writer.close()
    gencmd.close()
    return 0


def _write_usb(
    writer: TraceWriter,
    devices: dict[str, dict[str, Any]],
    previous: dict[str, dict[str, Any]] | None,
) -> None:
    """The full device list with the declared total; on a change, what was added and removed."""
    record: dict[str, Any] = {
        **now_fields(),
        "declared_total_ma": sum(d["max_ma"] or 0 for d in devices.values()),
        "devices": devices,
    }
    if previous is not None:
        record["added"] = sorted(set(devices) - set(previous))
        record["removed"] = sorted(set(previous) - set(devices))
        record["changed"] = sorted(
            port
            for port in set(devices) & set(previous)
            if devices[port] != previous[port]
        )
    writer.write("usb", record, sync=previous is not None)


def _ext5v_reader(gencmd: Gencmd) -> Callable[[], float]:
    def read() -> float:
        return parse_adc(gencmd("pmic_read_adc EXT5V_V"))["EXT5V_V"]

    return read


def _start_info(
    gencmd: Gencmd, boot: str, uv_path: Path | None, args: argparse.Namespace
) -> dict[str, Any]:
    throttled = _safe(lambda: parse_throttled(gencmd("get_throttled")))
    return {
        "boot_id": boot,
        "pid": os.getpid(),
        "transport": gencmd.transport,
        "uv_alarm_path": None if uv_path is None else str(uv_path),
        "settings": {
            "window_s": args.window_s,
            "rails_s": args.rails_s,
            "dip_v": args.dip_v,
            "fsync_s": args.fsync_s,
        },
        "reset": {
            "get_rsts": _safe(lambda: gencmd("get_rsts")),
            "power_reset": read_dt_words("power_reset"),
        },
        "supply": {
            "max_current_ma": read_dt_u32("max_current"),
            "usb_max_current_enable": read_dt_u32("usb_max_current_enable"),
            "usb_over_current_detected": read_dt_u32("usb_over_current_detected"),
            "sd_overcurrent": read_dt_u32("sd_overcurrent"),
            "usbpd_power_data_objects": read_dt_words("usbpd_power_data_objects"),
        },
        "throttled": None if throttled is None else f"0x{throttled:x}",
        "throttled_flags": None if throttled is None else decode_throttled(throttled),
        "uptime_s": _uptime_s(),
    }


def _safe(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _temp_c() -> float | None:
    milli = read_int_file(THERMAL_PATH)
    return None if milli is None else milli / 1000


def _uptime_s() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _default_out_dir() -> Path:
    for candidate in DEFAULT_OUT_DIRS:
        parent = Path(candidate).parent
        if parent.is_dir():
            return Path(candidate)
    return Path(DEFAULT_OUT_DIRS[-1])


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--out-dir", help="JSONL directory (default: the device data dir's power_trace)"
    )
    parser.add_argument(
        "--window-s", type=float, default=0.1, help="EXT5V summary window (default 0.1)"
    )
    parser.add_argument(
        "--rails-s", type=float, default=1.0, help="all-rails read interval (default 1)"
    )
    parser.add_argument(
        "--dip-v", type=float, default=4.75, help="log every EXT5V sample below this"
    )
    parser.add_argument(
        "--fsync-s", type=float, default=1.0, help="max seconds between fsyncs"
    )
    parser.add_argument(
        "--keep-hours", type=float, default=72, help="prune trace files older than this"
    )
    parser.add_argument(
        "--usb-s", type=float, default=2.0, help="USB device scan interval (default 2)"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0,
        help="stop after this many seconds (0: run)",
    )
    parser.add_argument(
        "--sample-interval-s",
        type=float,
        default=0.002,
        help="sleep between EXT5V samples (default 0.002, ~200 Hz; 0: as fast as the firmware "
        "answers, ~340 Hz on lb4a-9)",
    )
    parser.add_argument(
        "--stdout", action="store_true", help="also write every record to stdout"
    )
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())

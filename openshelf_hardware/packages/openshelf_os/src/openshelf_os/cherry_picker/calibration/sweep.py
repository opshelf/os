"""Flying laser sweeps on the cherry picker: one gantry axis flown at a steady feed while the
laser is read, each reading placed where the beam was when it was taken.

The per-read work is the LB4A's flying scan (laser_calibration/flying.py): its pass plan (lead-in
to reach the feed, lead-out past the end, the travel limits, the per-line time cap), its moving
reads (each depth shifted back by velocity x capture latency, reads whose encoder answered too
late dropped, arrival and stall checks) and its bounded bus reads. Only the loop around them is
the cherry picker's own, so stopping, locking and refusals stay the gantry's.

flying.py imports the LB4A robot, which imports the cherry picker, so this module is imported
inside CherryPickerGantry.sweep rather than at the top of gantry.py."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from hardware.exceptions import MotorError
from hardware.motors.motor import Motor, MotorStatus

from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import CherryPickerMotorName, RefusalCode
from openshelf_os.laser_calibration.defaults import FLYING_CAPTURE_LATENCY_MS
from openshelf_os.laser_calibration.flying import (
    FLYING_SCAN_ARRIVAL_TOLERANCE_MM,
    FLYING_SCAN_MAX_LINE_SECONDS,
    FLYING_SCAN_READ_TIMEOUT_S,
    FlyingScanReadOverrun,
    FlyingScanSafetyInterrupted,
    FlyingScanSample,
    _is_safety_blocked,
    _MovingReads,
    _PassPlan,
    _PassProgress,
    _plan_pass,
    _read_bounded,
    resolve_axis_rpm_for_feed,
)

LOG = logging.getLogger(__name__)

# The LB4A's laser-to-encoder capture latency. It has not been measured on the cherry picker's
# bus, so a sweep's edges may sit up to feed x (true latency - this) off until it is.
DEFAULT_CAPTURE_LATENCY_S = FLYING_CAPTURE_LATENCY_MS / 1000.0

# On lb4a-3 a request sent the moment the laser has answered sometimes reads back zeros or a stray
# laser frame instead of its own reply, as if the laser were slow to let go of the RS-485 line.
# Every laser read is followed by this pause before the next request on the bus.
LASER_BUS_RELEASE_S = 0.005
# A sweep skips a moving read that fails (a garbled reply), but gives up after this many in a row:
# by then the bus is down, not noisy.
MAX_FAILED_READS_IN_A_ROW = 3
# After a failed read, long enough for any stray bytes on the bus to finish arriving.
BUS_RECOVERY_S = 0.02

# Reads the laser: the distance in mm, or None when it saw nothing in range. Given a timeout,
# one try with no retries (a moving read must not hold the bus); given None, the normal retries.
DepthReader = Callable[[float | None], Awaitable[float | None]]


def plan_sweep(
    motor: Motor, axis: CherryPickerMotorName, start_mm: float, end_mm: float, feed_mm_s: float,
    capture_latency_s: float,
) -> tuple[int, _PassPlan]:
    """The rpm for `feed_mm_s` on `motor`, and the flying scan's plan for a pass from `start_mm`
    to `end_mm` at it: where the axis starts (a lead-in before `start_mm`, to be at feed by
    then) and ends (a lead-out past `end_mm`), both kept inside its travel. Refused with
    SWEEP_TOO_LONG when the pass would outlast the flying scan's per-line cap."""
    rpm = resolve_axis_rpm_for_feed(motor, feed_mm_s)
    if rpm is None:
        raise ValueError(f"{axis} has no mm-per-revolution to set a {feed_mm_s} mm/s feed from")
    try:
        plan = _plan_pass(
            scan_motor=motor, axis=axis, start_mm=start_mm, end_mm=end_mm, rpm=rpm,
            capture_latency_s=capture_latency_s,
        )
    except ValueError as exc:
        raise CherryPickerRefusal(
            RefusalCode.SWEEP_TOO_LONG,
            f"A {abs(end_mm - start_mm):.0f} mm {axis} sweep at {feed_mm_s} mm/s would take over "
            f"{FLYING_SCAN_MAX_LINE_SECONDS:.0f} s",
        ) from exc
    return rpm, plan


async def fly(
    motor: Motor, read_depth: DepthReader, plan: _PassPlan, *, axis: CherryPickerMotorName,
    start_mm: float, fixed_mm: float, rpm: int, capture_latency_s: float,
) -> tuple[list[FlyingScanSample], int, int]:
    """Fly `motor`, standing at the plan's start, to the plan's end at `rpm`, reading the laser
    then the encoder over and over; return the samples, how many reads were dropped as too late
    to place, and how many failed and were skipped. The caller holds the gantry's motion lock
    and has checked the targets.

    A settled sample is taken at the far end, and one at the start too when the plan has no
    full lead-in. Each laser read is followed by LASER_BUS_RELEASE_S before the next request.
    A moving read that fails or takes too long is skipped; MAX_FAILED_READS_IN_A_ROW of them
    raise FlyingScanReadOverrun. Raises MotorError when the axis faults or stops short of the
    end (a stop asked mid-sweep included), and FlyingScanSafetyInterrupted when the safety
    interlock trips; any failure stops the axis first."""
    samples: list[FlyingScanSample] = []
    started_at = time.monotonic()
    start_position_mm = float(await motor.get_position(strict=True))
    if not plan.has_full_lead_in:
        samples.append(
            FlyingScanSample(
                position_mm=start_position_mm,
                depth_mm=await _read_laser(read_depth, None),
                elapsed_s=time.monotonic() - started_at,
            )
        )
    reads = _MovingReads(
        samples=samples,
        # No grid to cover: the sweep keeps every sample rather than binning them.
        progress=_PassProgress(
            positions=None, every=1, started_at=started_at, label="cherry_picker_sweep",
            axis=axis, fixed_mm=fixed_mm,
        ),
        plan=plan,
        start_mm=start_mm,
        start_position_mm=start_position_mm,
        started_at=started_at,
        # The pause after the laser answers delays every encoder read by that much more than
        # the latency was measured with: the beam was that much further back.
        capture_latency_s=capture_latency_s + LASER_BUS_RELEASE_S,
    )
    failed_reads = 0
    failed_in_a_row = 0
    try:
        did_start = await motor.move_to_position_no_wait(plan.motion_end_mm, rpm=rpm)
        while did_start:
            if _is_safety_blocked(motor):
                raise FlyingScanSafetyInterrupted()
            try:
                depth_mm = await _read_bounded(
                    "laser", lambda: read_depth(FLYING_SCAN_READ_TIMEOUT_S)
                )
                laser_replied_at = time.monotonic()
                await asyncio.sleep(LASER_BUS_RELEASE_S)
                position_mm = float(
                    await _read_bounded(
                        "position",
                        lambda: motor.get_position(timeout_s=FLYING_SCAN_READ_TIMEOUT_S),
                    )
                )
            except FlyingScanReadOverrun as exc:
                failed_reads += 1
                failed_in_a_row += 1
                if failed_in_a_row >= MAX_FAILED_READS_IN_A_ROW:
                    raise
                LOG.warning("%s sweep skipped a failed read", axis, exc_info=exc)
                await asyncio.sleep(BUS_RECOVERY_S)
                if time.monotonic() - started_at > FLYING_SCAN_MAX_LINE_SECONDS:
                    raise TimeoutError(
                        f"{axis} sweep did not reach {plan.motion_end_mm:.2f} mm within "
                        f"{FLYING_SCAN_MAX_LINE_SECONDS:.0f} s"
                    ) from exc
                continue
            failed_in_a_row = 0
            sampled_at = time.monotonic()
            has_arrived = reads.record(
                depth_mm=depth_mm,
                position_mm=position_mm,
                laser_replied_at=laser_replied_at,
                sampled_at=sampled_at,
            )
            # A stalled axis has stopped or faulted: wait_for_move and the end check say which.
            if has_arrived or reads.note_motion_and_has_stalled(
                position_mm=position_mm, sampled_at=sampled_at
            ):
                break
            if sampled_at - started_at > FLYING_SCAN_MAX_LINE_SECONDS:
                raise TimeoutError(
                    f"{axis} sweep did not reach {plan.motion_end_mm:.2f} mm within "
                    f"{FLYING_SCAN_MAX_LINE_SECONDS:.0f} s"
                )
        status = await motor.wait_for_move()
        if status is not MotorStatus.STOPPED:
            raise MotorError(f"{axis} sweep ended with the drive {status.name}")
        # The laser reports the beam one capture latency late: wait it out, so the settled end
        # reading belongs to the position read with it.
        await asyncio.sleep(capture_latency_s)
        end_depth_mm = await _read_laser(read_depth, None)
        end_position_mm = float(await motor.get_position(strict=True))
        if plan.direction * (end_position_mm - plan.motion_end_mm) < -FLYING_SCAN_ARRIVAL_TOLERANCE_MM:
            raise MotorError(
                f"{axis} sweep stopped at {end_position_mm:.2f} mm, short of "
                f"{plan.motion_end_mm:.2f} mm"
            )
        samples.append(
            FlyingScanSample(
                position_mm=end_position_mm,
                depth_mm=end_depth_mm,
                elapsed_s=time.monotonic() - started_at,
                depth_position_mm=end_position_mm,
                velocity_mm_s=0.0,
            )
        )
    except BaseException:
        await _stop(motor, axis)
        raise
    return samples, reads.dropped_slow_reads, failed_reads


async def _read_laser(read_depth: DepthReader, timeout_s: float | None) -> float | None:
    """One laser read, then LASER_BUS_RELEASE_S before anything else goes on the bus."""
    depth_mm = await read_depth(timeout_s)
    await asyncio.sleep(LASER_BUS_RELEASE_S)
    return depth_mm


async def _stop(motor: Motor, axis: CherryPickerMotorName) -> None:
    """Stop `motor` after a failed sweep and forget its move, trying twice: a sweep usually
    fails because the bus misbehaved, which is when a stop write can fail too. Forgetting the
    move matters: Motor keeps a no-wait move to re-trigger after a safety pause, and a later
    resume would otherwise fly the sweep again. A stop that fails both times is logged, and the
    sweep's own failure is what the caller sees."""
    for attempt in (1, 2):
        try:
            await motor._stop_and_clear_motion()
            return
        except Exception as exc:  # the sweep's own failure is the one to raise
            LOG.warning("Stopping %s after a failed sweep failed (try %d)", axis, attempt, exc_info=exc)

import logging
import os
from typing import Any, Optional

import sentry_sdk

from openshelf_os import robot as r
import openshelf_os.robot.worker as r_worker
from openshelf_os.config.motor_models import MotorName
from openshelf_os.faults import FAULT_MESSAGES
from openshelf_os.common import (
    ConfigError,
    ConfigMissingError,
    ConfigValidationError,
)

from openshelf_os_server.core.init_progress import (
    OVERALL_DEGRADED,
    OVERALL_FAILED,
    OVERALL_INITIALIZING,
    OVERALL_READY,
    RobotInitTracker,
    get_init_tracker,
)
from openshelf_os_server.core.crash_video_recorder import (
    begin_motion_crash_artifacts,
    capture_motion_crash_artifacts,
)
from openshelf_os_server.core.printer_status import PrinterStatusProbeError, probe_printer_status
from openshelf_os_server.core.robot_events import RobotEventListener
from openshelf_os_server.core.storage import StorageService
from openshelf_os_server.core.bin_storage import BinStorageService, sync_robot_cell_locations
from openshelf_os_server.core.cherry_picker_shelf import assign_default_shelf
from openshelf_os_server.core.command_lifecycle import handle_worker_lifecycle, interrupted_mid_motion
from openshelf_os_server.core.manual_motion import get_manual_motion_operation
from openshelf_os_server.core import tray_clear, tray_latch
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.settings import check_config_requirements, get_root_config

logger = logging.getLogger(__name__)

robot_worker: Optional[r_worker.RobotWorker] = None
robot_instance: Optional["r.Robot"] = None
event_listener: Optional[RobotEventListener] = None
robot_initialization_error: Optional[str] = None
robot_initialization_error_type: Optional[str] = None
CRITICAL_MOTOR_COMPONENTS = {MotorName.X_AXIS, MotorName.Y_AXIS, MotorName.Z_AXIS, MotorName.STAGE, MotorName.ROTATE, MotorName.DOOR}
BARCODE_CONNECT_TIMEOUT_S = 5.0
SERVICE_RESTARTED_MID_MOTION_REASON = (
    "The service restarted while the robot was running a command. Check the robot, then reset it."
)


def _barcode_enabled() -> bool:
    return os.getenv("OPENSHELF_DISABLE_BARCODE", "false").lower() not in {"1", "true", "yes"}


def _printer_enabled() -> bool:
    try:
        return bool(get_root_config().printer.enabled)
    except Exception:
        return False


def _printer_device() -> str:
    return os.getenv("OPENSHELF_PRINTER_DEVICE", "/dev/usb/lp0")


async def _report_scanner_status(worker: r_worker.RobotWorker) -> None:
    if _barcode_enabled() is False:
        return
    tracker = get_init_tracker()
    try:
        connected = await worker.wait_scanner_connected(BARCODE_CONNECT_TIMEOUT_S)
    except Exception as exc:
        tracker.report("barcode", "failed", code="barcode_scanner_connect_failed")
        logger.warning("barcode scanner connect failed", exc_info=exc)
        return
    if connected is True:
        tracker.report("barcode", "ready")
    else:
        tracker.report("barcode", "failed", code=worker.describe_scanner_failure())


def _report_printer_status() -> None:
    if _printer_enabled() is False:
        return
    tracker = get_init_tracker()
    device = _printer_device()
    try:
        status = probe_printer_status(device)
    except PrinterStatusProbeError as exc:
        tracker.report("printer", "failed", code="printer_status_unreadable")
        logger.warning("printer status probe failed", exc_info=exc)
        return

    code = status.failure_code()
    if code is not None:
        tracker.report("printer", "failed", code=code)
        return

    detail = f"{device} (paper near end)" if status.paper_near_end is True else device
    tracker.report("printer", "ready", detail=detail)


def validate_robot_config() -> None:
    try:
        check_config_requirements(get_root_config())
        logger.info("Robot config validated successfully")
    except ConfigMissingError as err:
        logger.error("Config file not found: %s", err.path, exc_info=err)
        raise
    except ConfigValidationError as err:
        logger.error("Config validation failed:\n%s", err, exc_info=err)
        raise
    except ConfigError as err:
        logger.error("Config assertion failed: %s", err, exc_info=err)
        raise


def _home_on_init_enabled() -> bool:
    try:
        return bool(get_root_config().robot_app.home_on_init)
    except Exception:
        return True


async def _interrupted_tray_cells(session: Any) -> list[Any]:
    from openshelf_os_server.core.storage_layout import interrupted_tray_cells  # noqa: PLC0415 (imports this module)

    return await interrupted_tray_cells(session)


async def _is_any_tray_out() -> bool:
    from openshelf_os_server.core.storage_layout import is_any_tray_out  # noqa: PLC0415 (imports this module)

    async with AsyncSessionLocal() as session:
        return await is_any_tray_out(session)


async def _has_active_bin_workflow() -> bool:
    """Read recovered durable bin state before configuring hardware that may move."""
    async with AsyncSessionLocal() as session:
        bin_storage = BinStorageService(session)
        return await bin_storage.has_unfinished_motion() or bool(await _interrupted_tray_cells(session))


async def _interrupted_bin_crash_reason() -> Optional[str]:
    """Why the robot starts stopped: a tray motion was cut short and its tray is unaccounted for.

    The worker's crash state lives in memory, so a restart would otherwise drop the crash dialog
    that lists these trays, and nothing else lets the operator confirm them back on their shelves.
    """
    async with AsyncSessionLocal() as session:
        interrupted = await BinStorageService(session).crash_interrupted_workflows() or await _interrupted_tray_cells(
            session
        )
    if not interrupted:
        return None
    return "A tray or bin move was interrupted. Check that every tray and bin is on its shelf before resetting."


def _apply_startup_needs_home(
    worker: r_worker.RobotWorker,
    robot: "r.Robot",
    tracker: RobotInitTracker,
    home_on_init: bool,
    startup_home_skip_reason: Optional[str],
) -> None:
    critical_motor_components = set(CRITICAL_MOTOR_COMPONENTS)
    if MotorName.FRIDGE_DOOR in robot.get_init_component_names():
        critical_motor_components.add(MotorName.FRIDGE_DOOR)
    failed = tracker.failed_components(degrading_only=True)
    failed_motor_components = [component for component in failed if component in critical_motor_components]
    if home_on_init is False:
        if failed_motor_components:
            reason = "Startup failed for motion components: " + ", ".join(failed_motor_components)
        elif startup_home_skip_reason is not None:
            reason = startup_home_skip_reason
        else:
            reason = "Automatic homing disabled on initialization"
        worker.set_needs_home(reason, axes=sorted(critical_motor_components))
    elif failed_motor_components:
        reason = "Startup failed for motion components: " + ", ".join(failed_motor_components)
        worker.set_needs_home(reason, axes=failed_motor_components)


async def _cleanup_failed_worker(
    worker: Optional[r_worker.RobotWorker],
    listener: Optional[RobotEventListener],
) -> None:
    if listener is not None:
        try:
            await listener.stop()
        except Exception as stop_error:
            logger.warning("robot_event_listener_cleanup_failed: %s", stop_error, exc_info=True)
    if worker is not None:
        try:
            await worker.shutdown()
        except Exception as shutdown_error:
            logger.warning("robot_worker_cleanup_failed: %s", shutdown_error, exc_info=True)


def external_motion_active() -> bool:
    """Server-side motion the scheduled home must not start under; queueing a command is not motion."""
    return get_manual_motion_operation() not in {None, "robot_command_enqueue"}


async def init_robot_worker() -> None:
    """Bring up the robot in the background, reporting progress into the init tracker.

    This never raises: any failure is recorded as init state (tracker + error
    globals) so the background task that runs it cannot die silently and the
    server stays up regardless of hardware health.
    """
    global robot_worker, robot_instance, event_listener
    global robot_initialization_error, robot_initialization_error_type

    robot_initialization_error = None
    robot_initialization_error_type = None
    tracker = get_init_tracker()

    tracker.register_components(["config"])
    tracker.report("config", "configuring")
    try:
        logger.info("Validating robot configuration")
        validate_robot_config()
        tracker.report("config", "ready")
    except Exception as e:
        tracker.report("config", "failed", code="config_error")
        set_robot_initialization_error(e)
        tracker.set_overall(OVERALL_FAILED, code="config_error")
        logger.warning("robot_config_validation_failed: %s", e, exc_info=True)
        _capture_init_exception(e)
        return

    try:
        logger.info("Getting Robot")
        robot = r.Robot()
        robot_instance = robot
        robot.set_init_progress_reporter(tracker.report)
        tracker.register_components(robot.get_init_component_names())
        post_steps = ["command_worker"]
        if _barcode_enabled() is True:
            post_steps.append("barcode")
        if _printer_enabled() is True:
            post_steps.append("printer")
        tracker.register_components(post_steps)
        tracker.set_overall(OVERALL_INITIALIZING)
    except Exception as e:
        robot_instance = None
        set_robot_initialization_error(e)
        tracker.set_overall(OVERALL_FAILED, code="startup_failed")
        logger.warning("robot_constructor_failed: %s", e, exc_info=True)
        _capture_init_exception(e)
        return

    try:
        has_active_bin_workflow = await _has_active_bin_workflow()
    except Exception as e:
        set_robot_initialization_error(e)
        tracker.set_overall(OVERALL_FAILED, code="startup_failed")
        logger.warning("bin_workflow_state_query_failed: %s", e, exc_info=True)
        _capture_init_exception(e)
        return

    # A restart in the middle of a command left the tool wherever it stopped, possibly extended
    # into the IO box or holding a tray: no axis moves until the operator has looked and reset.
    restarted_mid_motion = interrupted_mid_motion()
    home_on_init = _home_on_init_enabled() and not has_active_bin_workflow and not restarted_mid_motion
    try:
        # The same durable facts, and the latch the tool keeps across restarts, say the gripper may
        # hold a tray: an unactivated one (after a power cut) cannot show otherwise, and activating
        # it then would teach it a wrong finger travel. The latch is wired before configure so a
        # deferral there is durable too.
        latched = tray_latch.read()
        robot.set_tray_latch(tray_latch.write, latched)
        startup_home_skip_reason = await robot.configure(
            isolate=True,
            home_on_init=home_on_init,
            tray_may_be_on_tool=has_active_bin_workflow or restarted_mid_motion or latched,
        )
        if restarted_mid_motion is True and startup_home_skip_reason is None:
            startup_home_skip_reason = SERVICE_RESTARTED_MID_MOTION_REASON
        if startup_home_skip_reason is not None:
            home_on_init = False
        logger.info("Built Robot")
    except Exception as e:
        set_robot_initialization_error(e)
        tracker.set_overall(OVERALL_FAILED, code="startup_failed")
        logger.warning("robot_configure_failed: %s", e, exc_info=True)
        _capture_init_exception(e)
        return

    worker: Optional[r_worker.RobotWorker] = None
    listener: Optional[RobotEventListener] = None
    try:
        tracker.report("command_worker", "configuring")
        async with AsyncSessionLocal() as session:
            storage_service = StorageService(session)
            occupied = await storage_service.get_all_occupied_cells()
            occupied_tuples = [(side, shelf_idx, cell_idx) for side, shelf_idx, cell_idx, _ in occupied]
            robot.sync_occupied_cells(occupied_tuples)
            try:
                await assign_default_shelf(session, robot._grid)
            except Exception as exc:
                # The default shelf is a convenience: the robot starts without it.
                logger.warning("The cherry picker's default shelf was not assigned", exc_info=exc)
            await sync_robot_cell_locations(session, robot)
            logger.info("Synced %d occupied cells from database", len(occupied_tuples))

        # It may still be in the IO box, until the scale reads empty.
        robot.scale_manager.set_tray_left(await _is_any_tray_out())

        robot.set_tray_clear_check(tray_clear.check_after_place)
        tray_clear.register_health()
        worker = r_worker.RobotWorker(
            robot,
            crash_artifact_provider=capture_motion_crash_artifacts,
            crash_artifact_begin_provider=begin_motion_crash_artifacts,
            command_lifecycle_callback=handle_worker_lifecycle,
            external_motion_active=external_motion_active,
        )
        _apply_startup_needs_home(worker, robot, tracker, home_on_init, startup_home_skip_reason)
        try:
            interrupted_reason = await _interrupted_bin_crash_reason()
        except Exception as e:
            # The trays can still be returned by scanning; never fail startup over the dialog.
            interrupted_reason = None
            logger.warning("interrupted_bin_query_failed: %s", e, exc_info=True)
        if interrupted_reason is not None:
            worker.set_crash_state(interrupted_reason)
        elif restarted_mid_motion is True:
            worker.set_crash_state(SERVICE_RESTARTED_MID_MOTION_REASON)
        logger.info("Got Instance")
        await worker.connect()
        logger.info("Robot worker connected")
        await _report_scanner_status(worker)
        await worker.start()
        logger.info("Worker started")

        listener = RobotEventListener(worker)
        await listener.start()
        logger.info("Robot event listener started")

        robot_worker = worker
        event_listener = listener
        tracker.report("command_worker", "ready")
        _report_printer_status()
    except Exception as e:
        tracker.report("command_worker", "failed", code="command_worker_start_failed")
        await _cleanup_failed_worker(worker, listener)
        set_robot_initialization_error(e)
        tracker.set_overall(OVERALL_FAILED, code="startup_failed")
        logger.warning("robot_worker_start_failed: %s", e, exc_info=True)
        _capture_init_exception(e)
        return

    failed = tracker.failed_components(degrading_only=True)
    if failed:
        tracker.set_overall(OVERALL_DEGRADED)
        reasons = tracker.failure_reasons(failed)
        # Error level so Sentry gets an event: a degraded start leaves axes unhomed and
        # every robot command refused until an operator homes them.
        logger.error("robot_initialized_degraded: failed_components=%s reasons=%s", failed, reasons)
    else:
        tracker.set_overall(OVERALL_READY)
        logger.info("robot_initialized_ready")

    try:
        await robot_worker.get_status_snapshot(force_refresh=True)
    except Exception as e:
        logger.warning("initial_status_snapshot_failed: %s", e, exc_info=e)


def _capture_init_exception(error: Exception) -> None:
    try:
        if sentry_sdk.is_initialized() is True:
            sentry_sdk.capture_exception(error)
    except Exception:
        pass


async def stop_robot_worker() -> None:
    global robot_worker, robot_instance, event_listener

    worker = robot_worker
    listener = event_listener
    shutdown_error: Optional[Exception] = None

    try:
        if worker is not None:
            try:
                await worker.shutdown()
            except Exception as error:
                shutdown_error = error
                logger.warning("robot_worker_shutdown_failed: %s", error, exc_info=True)

        if listener is not None:
            try:
                await listener.drain()
            except Exception as error:
                if shutdown_error is None:
                    shutdown_error = error
                logger.warning("robot_event_listener_drain_failed: %s", error, exc_info=True)
    finally:
        if listener is not None:
            try:
                await listener.stop()
                logger.info("Robot event listener stopped")
            except Exception as error:
                if shutdown_error is None:
                    shutdown_error = error
                logger.warning("robot_event_listener_stop_failed: %s", error, exc_info=True)

        robot_worker = None
        robot_instance = None
        event_listener = None

    if shutdown_error is not None:
        raise shutdown_error


async def get_robot_worker() -> r_worker.RobotWorker:
    if robot_worker is not None:
        return robot_worker

    raise ValueError("Robot Worker was Not Initialized")


def get_robot_instance() -> Optional["r.Robot"]:
    return robot_instance


def set_robot_initialization_error(error: Exception) -> None:
    global robot_initialization_error, robot_initialization_error_type

    robot_initialization_error = str(error)
    robot_initialization_error_type = type(error).__name__


def get_robot_health() -> dict[str, object]:
    tracker = get_init_tracker()
    snapshot = tracker.snapshot()
    overall = snapshot["phase"]
    failed = tracker.failed_components(degrading_only=True)

    if robot_worker is not None:
        status = "degraded" if failed else "ok"
        return {
            "status": status,
            "phase": overall,
            "failed_components": failed,
            "components": snapshot["components"],
        }

    if robot_initialization_error is not None:
        return {
            "status": "error",
            "phase": OVERALL_FAILED,
            "error": robot_initialization_error,
            "error_type": robot_initialization_error_type or "Error",
            "components": snapshot["components"],
        }

    if overall == OVERALL_INITIALIZING:
        return {
            "status": "initializing",
            "phase": overall,
            "components": snapshot["components"],
        }

    return {"status": "disabled", "phase": overall}

"""Shared API error construction and exception-to-status mapping.

Routes build HTTP errors with :func:`api_error` so every error body carries a
stable machine-readable ``code``. Exception types that represent client input
problems or known device states (rather than internal bugs) are registered on
the app with :func:`register_mapped_handlers`, so they become typed responses
without per-route ``try/except`` conversion. Starlette resolves the most
specific registered handler via the exception MRO, so subclasses keep their own
more specific mapping. ``RequestValidationError`` is registered there as well,
so FastAPI's raw list-of-field-problems 422 body is replaced by the shared
serializer instead of reaching the client.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any, cast

import sentry_sdk
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from openshelf_os.config.exceptions import ConfigError
from openshelf_os.exceptions import ConfigError as HardwareConfigError
from openshelf_os.faults import FAULT_MESSAGES, fault_code
from openshelf_os.robot.worker import (
    IO_BOX_HOLDS_TRAY_ERROR,
    IO_BOX_OCCUPIED_ERROR,
    PHYSICAL_ESTOP_REASON,
    REMOTE_STOP_MESSAGE,
    SCALE_UNREADABLE_ERROR,
    TRAY_ON_TOOL_CODE,
    TRAY_ON_TOOL_ERROR,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from openshelf_os_server.core.chemicals import ChemicalNotFound, ChemicalUnavailable
from openshelf_os_server.core.command_lifecycle import (
    CommandQueueFullError,
    CommandRequestConflictError,
    CommandTargetInFlightError,
)
from openshelf_os_server.core.validation import CellOccupiedError, ValidationError

logger = logging.getLogger(__name__)

# Exception types that are not code bugs. In an unhandled 500 they get a
# derived code and its CODE_MESSAGES sentence; str(exc) never reaches the
# message (config loader text embeds absolute paths, SQLAlchemy text the
# statement and bound parameters). Full detail remains in the log and Sentry,
# tied to the client by the correlation id.
SAFE_500_TYPES: tuple[tuple[type[BaseException], str], ...] = (
    (TimeoutError, "timeout"),
    (ConfigError, "config_error"),
    (HardwareConfigError, "config_error"),
    (SQLAlchemyError, "db_error"),
)


def internal_error_detail(exc: BaseException) -> tuple[str, str]:
    """Return the (code, message) for an unhandled exception's 500 body."""
    for exc_type, code in SAFE_500_TYPES:
        if isinstance(exc, exc_type):
            return code, CODE_MESSAGES.get(code, GENERIC_ERROR_MESSAGE)
    return "internal_error", CODE_MESSAGES["internal_error"]


def capture_unhandled_exception(
    exc: BaseException,
    path: str,
    method: str,
    correlation_id: str | None,
    *,
    enabled: bool,
) -> None:
    """Report an unhandled request exception to Sentry.

    The caller supplies the API-side enable decision; the SDK can also be
    initialized by the hardware side, so ``is_initialized`` alone is not a
    valid gate.
    """
    if enabled is False or sentry_sdk.is_initialized() is False:
        return
    with sentry_sdk.new_scope() as scope:
        if correlation_id:
            scope.set_tag("correlation_id", correlation_id)
        scope.set_tag("path", path)
        scope.set_tag("method", method)
        sentry_sdk.capture_exception(exc)


def request_correlation_id(request: Request) -> str | None:
    # CorrelationIdMiddleware stores the id on request.state (shared through the
    # scope) so layers outside the middleware can include it in error bodies.
    return getattr(request.state, "correlation_id", None)


# Default code per status, used when a string detail is standardized and the
# route did not supply its own code.
DEFAULT_STATUS_CODES: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "bad_request",
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "forbidden",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
    status.HTTP_409_CONFLICT: "conflict",
    status.HTTP_422_UNPROCESSABLE_ENTITY: "validation_failed",
    status.HTTP_429_TOO_MANY_REQUESTS: "queue_full",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "internal_error",
    status.HTTP_502_BAD_GATEWAY: "bad_gateway",
    status.HTTP_503_SERVICE_UNAVAILABLE: "service_unavailable",
    status.HTTP_504_GATEWAY_TIMEOUT: "timeout",
}


# Text shown when a message arrived empty, was a bare code word, or turned out
# to be server-side detail with nothing operator-usable left in it.
CODE_MESSAGES: dict[str, str] = {
    "fridge_not_calibrated": "Calibrate the fridge door positions first.",
    "fridge_not_configured": "The demo fridge is not enabled on this machine.",
    "tool_not_retracted": "Retract the tool before moving the fridge door.",
    "access_level_invalid": "Choose an access level and try again.",
    "access_level_not_found": "That access level no longer exists.",
    "admin_already_created": "The administrator account already exists.",
    "admin_role_unavailable": "The robot is not ready to create the administrator yet. Try again in a moment.",
    "audit_log_not_found": "That audit entry no longer exists.",
    "bad_gateway": "The machine could not reach a part it needs. Try again in a moment.",
    "bad_request": "The machine could not do what you asked. Reload and try again.",
    "barcode_required": "Enter the item barcode.",
    "barcode_taken": "That barcode is already in use.",
    "bin_access_denied": "This bin also holds items you cannot access. Ask a supervisor to retrieve it.",
    "bin_home_missing": "The bin's home cell is missing from storage.",
    "bin_item_delete_requires_admin": "Only an admin can delete an item that is in a bin.",
    "bin_item_edit_requires_admin": "Only an admin can change the size or access level of an item in a bin.",
    "bin_not_assigned": "No bin is assigned to this cell.",
    "bin_not_empty": "Empty the bin and return it first.",
    "bin_moving": "Wait for the bin to finish moving.",
    "bin_not_found": "That barcode is not a bin.",
    "bin_workflow_conflict": "The robot cannot do that right now. Wait for it to finish and try again.",
    "bin_workflow_not_found": "This bin task no longer exists.",
    "cabinet_not_configured": "This machine cannot open its doors.",
    "cabinet_release_control_failed": "The machine did not release. Check the machine status before releasing it again.",
    "cabinet_status_failed": "The machine's status could not be read. Try again.",
    "calibration_running": "The robot is calibrating.",
    "calibration_session_required": "No calibration session is active. Move to a cell first.",
    "calibration_test_failed": "The cycle test did not finish. Check the robot before continuing.",
    "calibration_test_not_running": "No calibration test queue is running.",
    "calibration_test_running": "A calibration test queue is already running.",
    "camera_not_found": "That camera is not set up on this machine.",
    "camera_unavailable": "That camera is not delivering frames.",
    "tray_clear_no_edge": "The tool camera does not show the platform edge. Empty and retract the tool, then calibrate again.",
    "tray_clear_unstable": "The tool camera frames did not agree. Keep the tool empty, retracted and still, then calibrate again.",
    "tray_clear_learning": "The tray check is learning the tool platform edge from shelf places ({count} of {total} so far). It stops nothing until then.",
    "tray_clear_inactive": "The tray check cannot judge the tool camera and is not protecting shelf places. Check the tool camera and its calibration.",
    "cas_number_invalid": "That CAS number is not valid.",
    "cell_assigned": "This cell is already assigned to a bin.",
    "cell_marked_empty": "That cell's bin type is Empty. Set it to Regular first.",
    "cell_not_calibrated": "That cell has no calibration point. Calibrate it first.",
    "cell_not_found": "That cell does not exist.",
    "cell_holds_bin": "This cell belongs to a multi-item bin.",
    "cell_holds_no_item": "This cell holds no item.",
    "cell_holds_item": "An item is stored in this cell. Retrieve it first.",
    "cell_not_set_up": "This cell has no tray size yet. Set it first.",
    "cell_occupied": "This cell holds a bin or a stored item. Move or remove it first.",
    "cell_size_required": "Set the cell's size before assigning a bin.",
    "cell_status_invalid": "That cell's status is not valid.",
    "cell_too_small": "The item does not fit in that cell. Choose a larger one.",
    "cell_tray_home": "The tray of this cell is already in place.",
    "cell_tray_out": "The tray of this cell is out. Put it back first.",
    "cell_unavailable": "That cell is not available. Choose another one.",
    "cells_required": "Choose at least one cell to update.",
    "chemical_not_found": "That chemical is not in the database.",
    "chemical_query_too_short": "Enter at least two characters.",
    "chemical_unavailable": "Chemical lookup is not available right now. Try again in a moment.",
    "command_not_found": "That robot command does not exist.",
    "config_changed": "The configuration changed since it was loaded. Reload it and apply your edits again.",
    "config_invalid": "The configuration is not valid. Fix the marked fields first.",
    "config_section_unknown": "That configuration section cannot be edited.",
    "conflict": "The robot cannot do that right now. Wait for it to finish and try again.",
    "cycle_test_barcode_unavailable": "A test barcode could not be generated. Clear old test items, then run the test again.",
    "cycle_test_location_mismatch": "The robot finished the move, but the database does not show the item where it should be.",
    "cycle_test_mode": "Store and retrieve cycle tests run only in development or mock mode because they create and delete items. Quick and motion tests run in any mode.",
    "cycle_test_motion_curtain": "The light curtain is blocked, so the IO door was not opened. Clear the curtain, then run the test again.",
    "cycle_test_motion_mock": "The motion cycle test moves the real motors, so it does not run in mock mode.",
    "cycle_test_motion_setup": "The motion cycle test could not work out where to move. Check the X, Y, rotate and door settings and the storage calibration.",
    "cycle_test_motion_stage": "Rotate cannot be cycled on this machine because turning the tool extends the stage. Deselect rotate, then start the test again.",
    "cycle_test_no_cells": "No cells match the test settings.",
    "cycle_test_not_paused": "The cycle test is not paused.",
    "cycle_test_not_running": "No cycle test is running.",
    "cycle_test_request_failed": "The cycle test could not reach the device API.",
    "cycle_test_restore_failed": "The cycle test could not put the inventory back. Restart the API to retry.",
    "cycle_test_running": "A cycle test is already running.",
    "db_error": "The machine could not save the change. Try again.",
    "demo_map_missing": "This barcode is not in the demo cell map. Turn off demo mode in the settings and restart the API to test any barcode.",
    "dev_user_missing": "The developer user is missing on this machine.",
    "development_mode_only": "That is available only in development mode.",
    "dimension_field_invalid": "Enter a {field} greater than zero.",
    "dimension_invalid": "Enter a size greater than zero.",
    "door_control_failed": "The machine's door did not move. Check that nothing blocks it before moving it again.",
    "door_positions_invalid": "Those IO door positions are not valid.",
    "io_door_tool_not_retracted": "The IO door did not move because the tool is not retracted. Retract or home the tool first.",
    "email_in_use": "That email already belongs to another operator.",
    "enqueue_failed": "The robot could not queue the command. Try again.",
    "emergency_stop": PHYSICAL_ESTOP_REASON,
    "remote_stop": REMOTE_STOP_MESSAGE,
    "error": "The machine could not complete the action. Check the machine status before trying again.",
    "forbidden": "You do not have permission to do that.",
    "frame_encode_failed": "The IO box camera image could not be read. Try again.",
    "grip_detection_disabled": "Gripper object detection is turned off on this machine, so the gripper cannot measure its open position.",
    "gripper_probe_cell_missing": "That side has no calibrated cell with a tray to measure the gripper on. Run the laser calibration first.",
    "grip_probe_failed": "The grip probe failed after {count} points.",
    "gripper_open_position_failed": "The gripper open position measurement failed.",
    "gripper_release_before_home_failed": "The gripper did not release before homing.",
    "grid_load_failed": "The shelf layout could not be read. Try again.",
    "grid_update_failed": "The shelf layout could not be saved. Try again.",
    "hardware_io": "A part of the machine did not respond. Check the machine and try again.",
    "home_required": "The robot needs to be reset before this can continue.",
    "home_required_calibration": "Home required before calibration movement.",
    "internal_error": "The machine could not complete the action. Check the machine status before trying again.",
    "invalid_location": "That cell is not valid.",
    "io_box_empty": "The IO box is empty. Place the tray in it first.",
    "io_box_holds_tray": IO_BOX_HOLDS_TRAY_ERROR,
    "io_box_occupied": IO_BOX_OCCUPIED_ERROR,
    "iobox_sizer_unavailable": "The IO box measure tool is not available. Try again.",
    "item_access_denied": "You do not have permission to retrieve this item.",
    "item_already_stored": "This item is already stored. Retrieve it before storing it again.",
    "item_details_required": "This item needs a name and size before it can be stored.",
    "item_not_found": "There is no item in that cell.",
    "label_print_failed": "The new label code is saved, but the printer did not print. The old label no longer works.",
    "label_scan_failed": "The label scan could not be sent. Try again.",
    "laser_calibration_failed": "The laser calibration failed. Check the robot, then run it again.",
    "laser_calibration_not_running": "No laser auto calibration is running.",
    "laser_calibration_running": "Laser auto calibration is already running.",
    "laser_read_failed": "The laser distance could not be read. Check that the laser is connected and its path is clear.",
    "laser_scope_invalid": "The laser calibration cannot start with these settings. Check the scope and the robot settings.",
    "layout_import_active": "An import is running. Finish it before changing the storage layout.",
    "location_add_failed": "The location could not be added.",
    "location_not_found": "That location does not exist.",
    "login_failed": "That sign-in did not work. Try again.",
    "login_rate_limited": "Too many sign-in attempts. Wait a moment and try again.",
    "method_not_allowed": "The machine could not do what you asked. Reload and try again.",
    "mock_mode_only": "That is available only in mock mode.",
    "mock_mode_unsupported": "Mock mode supports only store and retrieve.",
    "motor_alarm_latched": "A motor drive holds an alarm. Find its cause, clear it from the motor controls, then try again.",
    "motor_alarm_clear_failed": "The robot's alarm could not be cleared. Find the cause on the drive before clearing it again.",
    "motor_home_failed": "The robot could not be reset. Check the robot status before resetting it again.",
    "motor_move_failed": "The robot could not move. Check the robot status before moving it again.",
    "motor_not_configured": "That motor is not configured on this machine.",
    "motor_trial_settings_failed": "The Y test settings could not be applied or restored. Restart the robot before moving it again.",
    "movement_in_progress": "The robot is already moving. Wait for it to finish.",
    "no_compatible_bin": "No bin can take that item right now.",
    "not_found": "The machine could not find what you asked for. Reload and try again.",
    "offsets_incomplete": "Enter the X, Y and Z offset values together.",
    "onboarding_completed": "Setup is already finished.",
    "onboarding_state_unavailable": "The robot could not read its setup state. Try again.",
    "power_cycle_failed": "The machine could not power cycle that part. Check its power rail settings.",
    "power_rail_not_configured": "That power rail is not configured on this machine.",
    "queue_full": "The robot is busy. Wait for the current move to finish.",
    "recovery_user_missing": "The recovery user is missing on this machine.",
    "refresh_token_invalid": "Your sign-in expired. Sign in again.",
    "relay_identity_unavailable": "The relay service identity is not available.",
    "request_invalid": "That request could not be sent. Reload and try again.",
    "request_replay": "That request was already sent. Reload and try again.",
    "reserved_bin_barcode": "That barcode belongs to a bin. Scan the item barcode instead.",
    "reserved_tray_item": "That item is already stored in a bin. Use the bin workflow instead.",
    "reset_required": "The robot needs to be reset before this can continue.",
    "robot_busy": "The robot is busy with another task.",
    "robot_crashed": "The robot stopped on a fault. Inspect it and home it before running again.",
    "robot_disabled": "The robot is not set up to move. Check its settings.",
    "robot_not_initialized": "The robot has not started. Check the robot status.",
    "robot_restart_required": "The robot was shut down. Restart the service to start it again.",
    "role_in_use": "This role still has operators assigned to it. Reassign them first.",
    "role_name_in_use": "That role name is already in use.",
    "role_not_found": "That role no longer exists.",
    "safety_interruption": "The robot is paused by a safety interruption.",
    "safety_interruption_active": "The robot is still stopped. Clear the reason and try again.",
    "scale_calibration_failed": "The scale could not be calibrated. Check that it is steady and holds only the reference weight, then calibrate again.",
    "scale_config_failed": "The scale is not available on this machine.",
    "scale_not_enabled": "The machine scale is turned off in the settings.",
    "scale_read_failed": "Could not read the scale. Try again.",
    "scale_settings_failed": "The scale settings could not be saved. Try again.",
    "scale_tare_failed": "The scale could not be zeroed. Check that it is empty and steady, then zero it again.",
    "self_delete_forbidden": "You cannot delete the account you are signed in with.",
    "service_unavailable": "The machine is not ready. Try again in a moment.",
    "shelf_not_set_up": "A cell on this shelf has no position yet, so the shelf cannot be recalibrated. Contact support.",
    "shelf_not_found": "That shelf does not exist.",
    "shelf_occupied": "This shelf, or one above it, holds a bin or a stored item. Move or remove them first.",
    "target_in_flight": "The robot is already working on this item or cell. Wait for it to finish.",
    "timeout": "The robot took too long to respond. Check the robot status before trying again.",
    "token_invalid": "Your sign-in expired. Sign in again.",
    "tray_config_conflict": "The bin's settings conflict with the stored items. Check the bin's barcode and settings.",
    "shelf_incomplete": "A tray or bin of this shelf is still out. Put it back first.",
    "side_layout_unfinished": "A shelf on this side still needs recalibration, or a tray is out. Finish that in the storage layout first.",
    "side_not_calibrated": "This side of the machine was never fully calibrated. Contact support.",
    "tray_move_interrupted": "The tray move was interrupted. Check where the tray is before continuing.",
    "tray_fetch_failed": "The bin could not be fetched. Check the robot status before fetching it again.",
    TRAY_ON_TOOL_CODE: TRAY_ON_TOOL_ERROR,
    "tray_return_failed": "The bin could not be returned. Check the robot status before returning it again.",
    "access_level_mismatch": "This item's access level does not match this bin.",
    "barcode_from_file": "This item's barcode comes from the import file.",
    "barcode_generation_failed": "A barcode could not be generated. Try again.",
    "barcode_in_import": "Another item in this import already has this barcode.",
    "barcode_in_use": "This barcode already belongs to an item on this machine.",
    "barcode_is_badge": "This barcode is a sign-in badge.",
    "barcode_is_bin": "This barcode belongs to a bin.",
    "barcodes_exist": "Some barcodes in the file already exist on this machine.",
    "bin_not_arrived": "Wait for the bin to arrive.",
    "bin_not_batch": "This bin is not part of an import.",
    "import_active": "Another import is still running. Finish it before starting this one.",
    "import_gone": "That import is no longer on this machine.",
    "import_not_active": "This import is no longer running.",
    "import_order": "Load the items in the order the file lists them.",
    "import_rows_empty": "Choose at least one item to import.",
    "import_stopped": "This import was stopped.",
    "import_unit_gone": "That item is no longer in this import.",
    "invalid_barcode": "Barcode must be printable ASCII up to 255 characters.",
    "invalid_height": "Enter a height greater than zero.",
    "invalid_rows": "Some rows in the file cannot be imported.",
    "no_cell_fits": "No free storage cell fits this item. Choose another size or skip it.",
    "no_tray": "No bin is waiting to be returned.",
    "no_tray_free": "No multi-item bin with a free compartment fits this item. Skip it to continue.",
    "not_current": "That item does not belong in the bin.",
    "small_unit": "This item goes in a multi-item bin.",
    "too_many_units": "An import can load at most {max} units; this one has {count}.",
    "tray_active": "A bin is already out. Return it first.",
    "tray_full": "This bin is full. Return it to continue.",
    "tray_on_its_way_back": "Bin {bin} is on its way back. Fetch a bin again once it is home.",
    "tray_outside": "Return the current bin first.",
    "tray_outside_return": "Bin {bin} is outside the machine. Put it in the IO box and scan it to return it, then fetch a bin again.",
    "unit_not_measured": "Measure this item first.",
    "unit_not_pending": "That item was already handled.",
    "unit_not_skippable": "That item can no longer be skipped.",
    "unit_storing": "This item is already being stored.",
    "unit_wrong_tray": "This item does not fit this bin. Return the bin to get one that fits.",
    "unauthorized": "Your sign-in expired. Sign in again.",
    "unknown_item": "That item could not be found.",
    "user_not_found": "That operator account no longer exists.",
    "validation_failed": "Check the details you entered and try again.",
    "wifi_connect_failed": "The machine could not connect to that network. Try again.",
    "wifi_connect_failed_offline": "The machine could not connect and may now be offline.",
    "wifi_list_failed": "The network list could not be read. Try again.",
    "wifi_network_required": "Choose a network to connect to.",
    "wifi_radio_failed": "The Wi-Fi radio could not be switched. Try again.",
    "wifi_radio_only_uplink": "Wi-Fi is this machine's only internet connection. Connect ethernet before turning Wi-Fi off.",
    "wifi_unavailable": "Network settings are not available on this machine.",
    # Sentences outside the HTTP body: init progress, printer, scale, sizer and Wi-Fi
    # results. Each carries its code next to the sentence in the payload, so a client
    # renders its own copy instead of matching English text.
    "account_inactive": "That operator account is not active.",
    "admin_required": "Only an administrator can do that.",
    "axis_jog_failed": "The axis could not jog.",
    "calibration_abort_failed": "The calibration could not be aborted.",
    "cell_test_failed": "The cell test failed.",
    "barcode_item_taken": "That barcode belongs to an item.",
    "barcode_too_long": "That barcode is longer than {max} characters.",
    "bin_access_level_mismatch": "The item's access level differs from the other items in this bin.",
    "bin_cell_occupied": "The bin's cell has an item stored in it.",
    "bin_compartment_duplicate": "Two items in this bin are assigned to the same compartment.",
    "bin_compartment_required": "An item in this bin has no compartment.",
    "bin_confirmed_in_own_cell": "One of the confirmed items is stored in its own cell.",
    "bin_confirmed_mixed_levels": "The confirmed items have different access levels.",
    "bin_confirmed_no_fit": "One of the confirmed items does not fit this bin.",
    "bin_confirmed_no_volume": "The confirmed items need more space than this bin has.",
    "bin_confirmed_other_bin": "One of the confirmed items belongs to another bin.",
    "bin_compartment_changed": "The item's compartment changed since this task started.",
    "bin_confirmed_item_deleted": "One of the confirmed items was deleted.",
    "bin_confirmed_unknown_item": "The confirmed items include one that was never in this bin.",
    "bin_full": "This bin is full.",
    "bin_item_in_own_cell": "The item is stored in its own cell.",
    "bin_item_needs_measure": "The item needs its size measured before it can go in a bin.",
    "bin_item_no_longer_fits": "The item no longer fits this bin.",
    "bin_item_too_large": "The item's footprint is larger than every bin compartment.",
    "bin_item_too_tall": "The item is taller than every bin compartment.",
    "bin_not_enough_space": "This bin does not have enough space.",
    "bins_access_mismatch": "The bins with room hold items with a different access level.",
    "bins_full": "Every bin that fits this item is full.",
    "bins_out_of_service": "Every bin that fits this item is out of service. Check the cells in the storage layout.",
    "bins_outside": "Every bin that fits this item is outside the machine.",
    "no_bin_configured": "No bin is set up on this machine.",
    "weight_zero_invalid": "Enter a {field} of zero or more.",
    "barcode_scanner_connect_failed": "The barcode scanner did not connect.",
    "barcode_scanner_hid_mode": "The barcode scanner is in USB HID keyboard mode. Switch it to USB COM (serial) mode.",
    "barcode_scanner_not_detected": "The barcode scanner is not detected. Check its cable.",
    "bin_already_in_machine": "This bin is already in the machine.",
    "bin_contents_confirmed": "The bin's contents were already confirmed.",
    "bin_compartments_too_small": "The dividers leave no room in the compartments. Check the inside size and the number of columns and rows.",
    "bin_barcode_in_use": "Another bin already uses this code. Scan a different label or print one.",
    "bin_barcode_is_badge": "This code is a sign-in badge. Scan a different label or print one.",
    "bin_barcode_is_item": "This code belongs to an item. Scan a different label or print one.",
    "bin_gone": "This bin no longer exists.",
    "bin_holds_items": "This bin still holds items. Confirm that they are taken out first.",
    "bin_import_in_progress": "This bin is in use by an import. Finish it on the import screen.",
    "bin_items_access_denied": "This bin also holds items you cannot access: {items}. Ask a supervisor to retrieve it.",
    "bin_layout_change_not_empty": "Empty the bin and return it before changing its compartment layout.",
    "bin_on_its_way_out": "This bin is still on its way out.",
    "bin_or_item_gone": "This bin or item no longer exists.",
    "bin_outside_machine": "This bin is outside the machine.",
    "bin_place_for_return": "Place the bin in the IO box before returning it.",
    "bin_removal_not_empty": "Empty the bin and return it before removing it.",
    "bin_reset_required": "The robot needs to be reset before the bin can move.",
    "bin_return_scan_required": "Scan the bin's barcode to return it.",
    "bin_return_scan_required_again": "Scan the bin's barcode to start the return again.",
    "bin_task_conflict_delete": "Finish the bin task for this item before deleting it.",
    "bin_task_in_progress": "This item already has a bin task in progress.",
    "bin_wait_for_move": "Wait for the bin to finish moving.",
    "both_sides_selection_invalid": "Both-sides mode cannot be limited to a side, shelf or cell.",
    "bus_connect_failed": "The {name} bus did not connect. Check its cable and power.",
    "cabinet_start_failed": "The cabinet did not start. Check its connection.",
    "calibration_cell_unavailable": "That cell is disabled or under maintenance and cannot be used for calibration tests.",
    "camera_frame_timeout": "The camera sent no picture within {seconds} seconds.",
    "camera_not_set_up": "The camera is not set up.",
    "camera_start_failed": "The camera did not start. Check its cable.",
    "cell_bin_home": "That cell is a bin home and cannot be used for this calibration test.",
    "cell_reserved": "That cell is reserved. Choose another one.",
    "cell_item_occupied": "That cell already holds another item.",
    "cell_occupied_choose_another": "That cell is occupied. Choose another one.",
    "cell_status_choice_invalid": "Choose a cell status: available, occupied, maintenance or disabled.",
    "cherry_picker_start_failed": "The cherry picker did not start. Check its power and cables.",
    "cherry_picker_not_configured": "The cherry picker is not enabled on this robot.",
    "cherry_picker_not_homed": "Home the cherry picker before moving that motor.",
    "cherry_picker_out_of_range": "That position is outside the motor's travel.",
    "cherry_picker_z_not_up": "Raise Z before moving X or Y.",
    "cherry_picker_axis_moving": "Wait for the cherry picker to stop before moving another axis.",
    "cherry_picker_busy": "The cherry picker is already moving. Wait for it to stop.",
    "cherry_picker_move_failed": "The cherry picker motor did not move. Check its power and cable.",
    "cherry_picker_pick_failed": "The cherry picker did not finish the pick. Check the gripper before moving it.",
    "cherry_picker_place_failed": "The cherry picker did not finish the place. Check the gripper before moving it.",
    "cherry_picker_home_failed": "The cherry picker did not finish homing. Check its power and cables.",
    "cherry_picker_no_home": "The revolute has no home. Move it to a position instead.",
    "cherry_picker_laser_not_fitted": "The cherry picker laser is not enabled on this robot. Turn it on in settings first.",
    "cherry_picker_labware_empty": "No well in that slot's labware holds a tube. Fill the labware or pick from another slot.",
    "cherry_picker_labware_full": "Every well in that slot's labware holds a tube. Empty a well or place in another slot.",
    "cherry_picker_gripper_alarm": "The tube gripper drive raised an alarm and ignores commands. Home the tube gripper, then try again.",
    "cherry_picker_laser_sweep_failed": "The laser sweep did not finish. Check the cherry picker's power and cables, then home it.",
    "cherry_picker_shelf_calibration_incomplete": "The sweeps do not yet find the shelf. Run every edge line until it finds the edge, and every divider line until they find the same dividers.",
    "cherry_picker_slot_occupied": "A slot the new layout drops holds labware. Remove it before saving the calibration.",
    "cherry_picker_well_empty": "That well is marked empty. Mark it occupied if it holds a tube.",
    "cherry_picker_well_occupied": "That well is marked occupied. Choose an empty well, or mark it empty if it is.",
    "cherry_picker_shelf_calibration_save_failed": "The shelf calibration was not saved. Try again.",
    "cherry_picker_unknown_labware": "That labware is not one of the cherry picker's labware files. Choose one from the list.",
    "cherry_picker_slot_full": "That slot already holds labware.",
    "cherry_picker_labware_save_failed": "The labware was not saved to the slot. Try again.",
    "cherry_picker_labware_remove_failed": "The labware was not removed from the slot. Try again.",
    "cherry_picker_occupancy_save_failed": "The well was not marked. Try again.",
    "cherry_picker_sweep_too_long": "That laser sweep would take too long. Raise the feed or shorten the sweep.",
    "cherry_picker_unknown_slot": "That slot is not on the cherry picker's shelf.",
    "cherry_picker_empty_slot": "That slot holds no labware. Add labware to it first.",
    "cherry_picker_unknown_well": "That well is not on the labware in that slot.",
    "cherry_picker_cherry_pick_failed": "The cherry picker did not finish moving the tube. Check the gripper before moving it.",
    "cherry_picker_laser_calibration_incomplete": "Set the gantry and laser positions, with a laser reading, before setting the calibration.",
    "cherry_picker_laser_calibration_failed": "The cherry picker position was not recorded. Check its power and cables.",
    "cherry_picker_laser_calibration_save_failed": "The laser calibration was not saved. Try again.",
    "reserved_rack_barcode": "That barcode belongs to a rack. Scan the item barcode instead.",
    "barcode_rack_taken": "That barcode belongs to a rack.",
    "barcode_is_rack": "This barcode belongs to a rack.",
    "cherry_picker_shelf_assigned": "This shelf is assigned to the cherry picker. Clear the assignment first.",
    "cherry_picker_shelf_not_found": "That shelf is not on the front of the storage grid, or has no cells.",
    "cherry_picker_shelf_in_use": "That shelf holds a stored item or a bin's home. Move them first.",
    "cherry_picker_shelf_not_empty_type": "Set every cell on that shelf to bin type Empty first.",
    "rack_barcode_required": "Enter the rack barcode.",
    "rack_not_found": "That barcode is not a registered rack.",
    "rack_barcode_taken": "That barcode is already used by another rack.",
    "rack_occupancy_grid_invalid": "The occupancy grid needs one 1 or 0 for every well of the labware.",
    "rack_stored": "That rack is stored or docked. Retrieve it before removing it.",
    "rack_docked": "That rack is docked under the cherry picker. Undock it first.",
    "rack_not_docked": "That rack is not docked under the cherry picker.",
    "rack_not_stored": "That rack is not stored. Store it at the IO box first.",
    "rack_not_in_labware_cell": "That rack is not in a Labware cell. Retrieve it and store it again.",
    "rack_needs_labware_cell": "A rack is stored only in a Labware cell. Choose a Labware cell or leave the cell unset.",
    "no_labware_cell_free": "No Labware cell is free. Set a free cell's bin type to Labware, or retrieve a rack.",
    "cell_marked_labware": "That cell's bin type is Labware. Set it to Regular first.",
    "labware_cell_holds_rack": "A rack is stored in that cell. Retrieve the rack first.",
    "cherry_picker_no_shelf": "Assign a shelf to the cherry picker first.",
    "cherry_picker_slot_cells_mismatch": "The cherry picker's shelf needs one cell per calibrated slot before a rack can dock.",
    "cherry_picker_cell_taken": "Another rack is docked under that slot.",
    "cherry_picker_bins_docked": "A rack is docked under the cherry picker. Undock it first.",
    "cherry_picker_not_clear": "The cherry picker could not move clear of the front shelves. Check it, then start again.",
    "cherry_picker_rack_docked": "That slot holds a docked rack. Undock the rack instead.",
    "cherry_picker_tool_at_shelf": "The robot's tool is at or above the cherry picker's shelf. Move it lower or home the robot, then try again.",
    "cherry_picker_tool_position_unknown": "The robot's tool position is not known. Home the robot before moving the cherry picker.",
    "command_invalid_for_robot": "That command is not valid for the robot right now. Check the cell and try again.",
    "command_worker_start_failed": "The robot command worker did not start.",
    "container_weight_required": "Enter the container weight together with the net weight.",
    "container_weights_barcode_required": "Enter the item barcode before entering container weights.",
    "dimension_and_weight_invalid": "Enter a size and weight greater than zero.",
    "fridge_door_move_failed": "The fridge door could not move.",
    "fridge_position_out_of_range": "The fridge position must be within {lower}-{upper} mm.",
    "fridge_positions_invalid": "Fridge positions must satisfy {lower} <= left < center < right <= {upper}.",
    "fridge_home_failed": "The fridge door did not home. Check that its path is clear.",
    "fridge_home_tool_not_retracted": "The fridge door did not home because the tool is not retracted.",
    "fridge_motor_start_failed": "The fridge door motor did not start. Check its connection.",
    "fridge_runtime_unavailable": "The fridge door is not available in the active runtime.",
    "gross_mass_invalid": "That gross mass is not valid.",
    "homing_failed": "Homing failed. Check the motor before homing it again.",
    "homing_obstructed": "Homing failed. Check for an obstruction, then home it again.",
    "x_stage_home_required": "The x axis and stage have to home first.",
    "z_stage_home_required": "The z axis and stage have to home before the y axis.",
    "y_jog_requires_retract": "The tool is extended, so the y axis jogs at most {max_mm} mm at a time. Use a smaller step or retract the tool first.",
    "y_jog_outside_iobox_window": "The tool is extended in the IO box, so the y axis stays between {min_mm} and {max_mm} mm. Retract the tool first to move farther.",
    "iobox_jog_session_required": "The tool is extended outside the IO box. Move to an IO box position first, or retract the tool.",
    "iobox_pickup_y_invalid": "The IO box pickup low y position cannot exceed the pickup high y position.",
    "iobox_pickup_not_calibrated": "Calibrate the IO box pickup low and high positions first.",
    "startup_failed": "The robot did not start. Check the robot status.",
    "homing_safety_stopped": "Homing was stopped by a safety guard. Clear it, then home it again.",
    "homing_stopped": "Homing was stopped before it finished. Home it again.",
    "homing_timeout": "Homing timed out. Check for an obstruction, then home it again.",
    "io_door_positions_invalid": "The IO door close position must be less than the open position.",
    "iobox_axis_jog_failed": "The IO box axis could not jog.",
    "iobox_multi_item_test_failed": "The IO box multi-item test failed.",
    "iobox_test_failed": "The IO box test failed.",
    "iobox_measure_failed": "The IO box measurement failed. Try again.",
    "iobox_tof_unavailable": "The IO box distance sensor did not respond. Check the sensor connection.",
    "iobox_tof_no_reading": "The distance sensor returned no reading.",
    "item_dimension_required": "Enter the item {field}.",
    "item_in_bin": "This item is already in a bin.",
    "item_in_other_bin": "This item is already in another bin.",
    "label_not_target_item": "The scanned label is not the item to take.",
    "laser_calibration_scope_conflict": "Laser auto calibration is already running with a different scope.",
    "laser_start_failed": "The laser did not start. Check that it is connected.",
    "light_curtain_start_failed": "The light curtain did not start. Check its connection.",
    "motor_bus_connect_failed": "The motor bus did not connect. Check its cable and power.",
    "motor_bus_offline": "The motor bus is not connected.",
    "motor_config_failed": "The motor could not be configured. Check its drive and cable.",
    "motor_settings_restore_failed": "The motor settings were not restored after homing. Check the drive.",
    "name_required": "Enter the item name.",
    "negative_value_invalid": "The {field} cannot be negative.",
    "pre_home_approach_y_only": "Skipping the pre-home approach is only supported for the Y axis.",
    "printer_cover_open": "The printer cover is open.",
    "printer_cutter_stuck": "The printer cutter is stuck. Clear it, then print again.",
    "printer_error": "The printer has an error. Restart the printer.",
    "printer_feed_button_held": "The printer feed button is held.",
    "printer_offline": "The printer is offline.",
    "printer_paper_out": "The printer is out of paper.",
    "printer_recovering": "The printer is recovering from an error. Wait a moment.",
    "printer_status_unreadable": "The printer status could not be read. Check that the printer is connected and on.",
    "printer_unrecoverable_error": "The printer has an error it cannot recover from. Restart the printer.",
    "printer_waiting_online": "The printer is waiting to come back online.",
    "robot_move_to_cell_failed": "The robot could not move to the cell.",
    "robot_move_to_iobox_failed": "The robot could not move to the IO box position.",
    "robot_manual_move_busy": "The robot is busy with a manual move.",
    "robot_not_running": "The robot is not running.",
    "robot_queue_busy": "The robot has other tasks waiting.",
    "rotation_tool_not_clear": "The tool is not clear to move. Retract the tool and home the rotation, then try again.",
    "rotation_x_window": "The x axis is not homed, so it is not moved for the turn. Move the x axis to between {min} and {max} mm, then turn the tool.",
    "scale_bus_disconnected": "The scale bus is not connected.",
    "scale_unreadable": SCALE_UNREADABLE_ERROR,
    "scale_weight_command_failed": "The scale did not take the weight calibration command. Check its cable, then calibrate again.",
    "scale_weight_failed": "Failed weight calibration. Check that the zero calibration succeeded and only the reference weight is on the scale, then calibrate again.",
    "scale_weight_timeout": "The scale weight calibration did not finish in time. Check that only the reference weight is on the scale, then calibrate again.",
    "scale_zero_command_failed": "The scale did not take the zero calibration command. Check its cable, then calibrate again.",
	"scale_zero_failed": "The scale rejected the zero calibration. Check that the scale is empty and steady, then calibrate again.",
    "scale_zero_timeout": "The scale zero calibration did not finish in time. Check that the scale is empty and steady, then calibrate again.",
    "servo_config_failed": "The servo could not be configured. Check its cable.",
    "shelf_required_with_cell": "Choose a shelf when you choose a cell.",
    "side_required_with_selection": "Choose a side when you choose a shelf or cell.",
    "stage_nudge_distance_missing": "The stage nudge distance is not set in the robot settings.",
    "stage_travel_limit_missing": "The stage motor has no travel limit configured.",
    "stage_move_failed": "The stage could not move.",
    "tool_home_failed": "The tool could not be homed.",
    "tool_motors_home_failed": "The tool motors could not be homed.",
    "tool_recover_failed": "The tool could not recover.",
    "tool_recover_required": "Recover the tool before calibration movement.",
    "tool_retract_failed": "The tool could not retract.",
    "tool_retract_rotation_blocked": "The tool could not retract far enough to rotate.",
    "tool_rotate_failed": "The tool could not rotate.",
    "tool_motors_not_configured": "The tool motors are not configured on this machine.",
    "trial_current_invalid": "A trial current cannot exceed the configured Y current.",
    "trial_descent_limits_invalid": "The trial must descend between the Y travel limits.",
    "trial_pause_invalid": "The pause must fall between the end and the start of the descent.",
    "trial_speed_invalid": "A trial speed cannot exceed the configured Y speed.",
    "value_out_of_range": "The {field} must be between 0 and {limit} mm, not {value} mm.",
    "weight_conflict": "Enter either the gross weight or the net weight, not both.",
    "weight_invalid": "Enter a weight greater than zero.",
    "wifi_connected": "Connected to {ssid}.",
    "z_offset_deviation": "These Z offsets are more than {limit} mm from the cell's {reference} mm: {offsets}.",
    "z_place_extension_missing": "The Z place extension is not set in the robot settings.",
    # Robot fault codes, shared with the worker's failure events.
    **FAULT_MESSAGES,
}

GENERIC_ERROR_MESSAGE = CODE_MESSAGES["error"]

_PARAM_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def render_sentence(code: str, params: Mapping[str, Any] | None = None) -> str:
    """The code's canonical sentence with its structured params filled in.

    This is the one place a client-facing English sentence is composed. A code whose
    sentence has placeholders is only ever raised with the full param set (enforced by
    tests/test_error_handling.py), so an unfilled placeholder means a bug, not a state
    a client should see.

    ``params["action_code"]`` composes a second sentence in front: a motion failure names
    what the operator was doing ("The tool could not retract.") and then the classified
    cause ("A motor stalled..."). Both codes reach the client, so a localizing client
    renders both sentences in its own language.
    """
    template = CODE_MESSAGES.get(code, GENERIC_ERROR_MESSAGE)
    filled = _fill_params(template, params)
    action = (params or {}).get("action_code")
    if isinstance(action, str) and action != "":
        prefix = _fill_params(CODE_MESSAGES.get(action, GENERIC_ERROR_MESSAGE), params)
        return f"{prefix} {filled}"
    return filled


def _fill_params(template: str, params: Mapping[str, Any] | None) -> str:
    if not params:
        return template
    return _PARAM_PLACEHOLDER.sub(
        lambda match: (
            str(params[match.group(1)]) if match.group(1) in params else match.group(0)
        ),
        template,
    )


# Text that is never worth showing: a traceback, a formatted statement, or a
# stack frame. The server log and Sentry keep the real detail.
_TECHNICAL_MARKERS = (
    "Traceback (most recent call last)",
    "[SQL:",
    '.py", line ',
    ".py', line ",
)

# Absolute paths on the device: a slash not glued to a preceding word, then a
# lowercase root (or macOS /Users), so "3/4 inch", "tray/bin" and relative
# paths like data/config.json are left alone.
_SERVER_PATH = re.compile(
    r"(?<![\w./])['\"]?/(?:[a-z][\w.@+-]*|Users)(?:/[\w.@+-]+)*/?['\"]?"
)

# A leading identifier token, e.g. "Z_EXTENSION_PLACE not configured" or
# "shelf_idx must be non-negative". An identifier token carries an underscore
# before its end; a trailing underscore ("shelf_ a") is an ordinary word and
# gets sentence-cased like the rest of the text.
_IDENTIFIER_START = re.compile(r"^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+(?=\s|$)")

# The whole message is one identifier: a route sent a code word, not a sentence.
_CODE_WORD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Function words left dangling when the path that was their object is removed
# ("reading from /dev/ttyUSB0", "failed on /proc/self/status"). "to" is also
# an infinitive marker ("failed to write"), so it only dangles as the final
# word or directly before the removed path.
_DANGLING_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "before",
        "for",
        "from",
        "in",
        "on",
        "to",
        "the",
        "with",
        "after",
    }
)
# Prepositions that may stand one content word away from their object
# ("after clearing /dev/usb/lp0"); articles and "to" never do.
_DANGLING_PREPOSITIONS = frozenset(
    {
        "after",
        "at",
        "before",
        "for",
        "from",
        "in",
        "on",
        "with",
    }
)


def _path_removal_dangles(words: list[str], preceding: list[tuple[str, str]]) -> bool:
    """True when removing the path left a function word without its object."""
    if len(words) == 0 or words[-1].lower() in _DANGLING_WORDS:
        return True
    for immediate, one_before in preceding:
        if immediate in _DANGLING_WORDS or one_before in _DANGLING_PREPOSITIONS:
            return True
    return False


def normalize_operator_message(message: str, code: str) -> str:
    """Return one sentence-case operator sentence for a client-visible message.

    Messages reach here from routes, mapped exceptions and 500 handlers, so the
    input ranges from hand-written copy to a driver exception. Client text is
    always a sentence; the technical detail stays in the log, tied to the client
    by the correlation id.
    """
    fallback = CODE_MESSAGES.get(code, GENERIC_ERROR_MESSAGE)
    text = " ".join((message or "").split("\n")[0].split())
    if text == "":
        return fallback
    if _CODE_WORD.match(text) is not None:
        # A route that had nothing to say sent a code as the message.
        return CODE_MESSAGES.get(text.lower(), fallback)
    if any(marker in text for marker in _TECHNICAL_MARKERS):
        return fallback
    if _SERVER_PATH.search(text) is not None:
        # Words immediately before each removed path, so a function word that
        # lost its object ("reading from /dev/ttyUSB0") is still detectable
        # after the path is gone.
        preceding = []
        for match in _SERVER_PATH.finditer(text):
            before = text[: match.start()].split()
            preceding.append(
                (
                    before[-1].lower() if before else "",
                    before[-2].lower() if len(before) >= 2 else "",
                )
            )
        text = " ".join(_SERVER_PATH.sub("", text).split()).strip(":,-;'\" ")
        if len(text) < 4:
            return fallback
        if _path_removal_dangles(text.split(), preceding):
            return fallback
    if _IDENTIFIER_START.match(text) is None:
        text = text[0].upper() + text[1:]
    if not text.endswith((".", "?", "!")):
        text = f"{text}."
    return text


class CherryPickerNotClearError(RuntimeError):
    """The cherry picker could not be homed and held still for robot motion near its shelf.
    The cause is logged where it is raised."""


# Exceptions whose text is empty or driver output, by the code that describes them.
_FAILURE_TYPE_CODES: tuple[tuple[type[BaseException], str], ...] = (
    (CherryPickerNotClearError, "cherry_picker_not_clear"),
    (asyncio.QueueFull, "queue_full"),
    (CommandQueueFullError, "queue_full"),
    (CommandTargetInFlightError, "target_in_flight"),
    (CommandRequestConflictError, "request_replay"),
    (TimeoutError, "timeout"),
    (OSError, "hardware_io"),
)


def failure_detail(exc: BaseException, fallback_code: str) -> tuple[str, str]:
    """(code, operator sentence) for a failure recorded outside an HTTP body: a workflow
    error, a command result. The exception itself belongs in the log."""
    code = fault_code(exc) or next(
        (code for exc_type, code in _FAILURE_TYPE_CODES if isinstance(exc, exc_type)),
        fallback_code,
    )
    return code, CODE_MESSAGES[code]


def strip_legacy_debug(payload: Any) -> Any:
    """Robot events and command results persisted before the developer `debug` channel
    was removed still carry the exception chain under `debug`; it never reaches a client.
    The event log has no retention, so those rows stay readable."""
    if isinstance(payload, dict) is False or "debug" not in payload:
        return payload
    return {key: value for key, value in payload.items() if key != "debug"}


def client_detail(request: Request, detail: dict[str, Any]) -> dict[str, Any]:
    """Add the correlation id that ties a body to the server log."""
    correlation_id = request_correlation_id(request)
    if correlation_id:
        detail["correlation_id"] = correlation_id
    return detail


# Status per robot fault code when a route surfaces one; anything else is a 503.
_FAULT_STATUS: dict[str, int] = {
    "motor_timeout": status.HTTP_504_GATEWAY_TIMEOUT,
    "rotation_blocked": status.HTTP_409_CONFLICT,
    "y_axis_tool_not_retracted": status.HTTP_409_CONFLICT,
    "grip_dropped": status.HTTP_409_CONFLICT,
    "grip_io_box_failed": status.HTTP_409_CONFLICT,
    "grip_pick_failed": status.HTTP_409_CONFLICT,
    "grip_release_failed": status.HTTP_409_CONFLICT,
    "tray_left_on_tool": status.HTTP_409_CONFLICT,
}


def classify_hardware_error(exc: BaseException) -> tuple[int, str] | None:
    """Return a (status, code) more specific than a route's catch-all, if the chain has one."""
    code = fault_code(exc)
    if code is None:
        return None
    return _FAULT_STATUS.get(code, status.HTTP_503_SERVICE_UNAVAILABLE), code


def hardware_api_error(
    exc: BaseException,
    status_code: int,
    code: str,
    message: str = "",
    params: Mapping[str, Any] | None = None,
) -> HTTPException:
    """``api_error`` for a failed hardware action, under the most specific code the
    exception chain supports; the route's own code and copy are the fallback."""
    classified = classify_hardware_error(exc)
    if classified is None:
        return api_error(status_code, code, message, params)
    return api_error(classified[0], classified[1], "")


def error_detail(
    message: str,
    code: str,
    params: Mapping[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build the structured error body: ``{"message", "code", "params"}``.

    An empty ``message`` renders the code's canonical sentence from ``params``, which is
    how every client-facing sentence is built: the code identifies it, the params carry
    the values. ``params`` reaches the client unchanged so a localizing client renders
    its own copy of the same sentence instead of matching English text.
    """
    detail: dict[str, Any] = {}
    if message == "":
        detail["message"] = render_sentence(code, params)
    else:
        detail["message"] = normalize_operator_message(message, code)
    detail["code"] = code
    if params:
        detail["params"] = dict(params)
    detail.update(extra)
    return detail


def api_error(
    status_code: int,
    code: str,
    message: str = "",
    params: Mapping[str, Any] | None = None,
    **extra: Any,
) -> HTTPException:
    """Build an ``HTTPException`` whose detail carries message, code and params."""
    return HTTPException(
        status_code=status_code, detail=error_detail(message, code, params, **extra)
    )


def standardize_http_detail(exc: StarletteHTTPException) -> Any:
    """Wrap string details into the structured form; dict/list pass through.

    A dict detail keeps its own keys but always ends up with a usable ``message``
    and ``code``, because both the kiosk and the developer UI show them as they
    arrive.
    """
    if isinstance(exc.detail, str):
        # Starlette's own 404/405 carry the bare reason phrase ("Not Found"), not copy.
        is_reason_phrase = exc.detail == HTTPStatus(exc.status_code).phrase
        return error_detail(
            "" if is_reason_phrase else exc.detail,
            DEFAULT_STATUS_CODES.get(exc.status_code, "error"),
        )
    if isinstance(exc.detail, dict):
        detail = dict(exc.detail)
        code = str(
            detail.get("code") or DEFAULT_STATUS_CODES.get(exc.status_code, "error")
        )
        detail["code"] = code
        message = detail.get("message")
        if isinstance(message, str) and message != "":
            # A non-string message is not operator copy; its repr must not reach the wire.
            detail["message"] = normalize_operator_message(message, code)
        else:
            params = detail.get("params")
            detail["message"] = render_sentence(
                code, params if isinstance(params, dict) else None
            )
        return detail
    return exc.detail


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # Mirrors Starlette's default HTTPException handler, but standardizes
    # string details into the structured {message, code} form.
    http_exc = cast(StarletteHTTPException, exc)
    detail = standardize_http_detail(http_exc)
    # Only an explicit `raise ... from exc`: an implicit __context__ is usually a 4xx or polled lookup.
    cause = http_exc.__cause__
    if cause is not None:
        # Clients get one sentence and a correlation id; the failure behind it lives here.
        code = detail.get("code") if isinstance(detail, dict) else None
        logger.warning(
            f"{http_exc.status_code} {code} {request.method} {request.url.path} "
            f"(correlation_id={request_correlation_id(request)})",
            exc_info=cause,
        )
    if isinstance(detail, dict):
        detail = client_detail(request, detail)
    return JSONResponse(
        content={"detail": detail},
        status_code=http_exc.status_code,
        headers=http_exc.headers or {},
    )


# Exception types that map to a fixed status and code. These are expected
# conditions (client input problems, missing hardware, state conflicts), not
# bugs: their message is safe to surface to the client.
MAPPED_EXCEPTIONS: list[tuple[type[Exception], int, str]] = [
    (CellOccupiedError, status.HTTP_409_CONFLICT, "conflict"),
    (ValidationError, status.HTTP_422_UNPROCESSABLE_ENTITY, "validation_failed"),
    (ChemicalNotFound, status.HTTP_404_NOT_FOUND, "chemical_not_found"),
    (ChemicalUnavailable, status.HTTP_503_SERVICE_UNAVAILABLE, "chemical_unavailable"),
    (IntegrityError, status.HTTP_409_CONFLICT, "conflict"),
    (asyncio.TimeoutError, status.HTTP_504_GATEWAY_TIMEOUT, "timeout"),
    (OSError, status.HTTP_503_SERVICE_UNAVAILABLE, "hardware_io"),
]

# Extra response headers per mapped code; the unavailable-chemical 503 keeps
# the Retry-After hint clients relied on before this mapping.
MAPPED_HEADERS: dict[str, dict[str, str]] = {
    "chemical_unavailable": {"Retry-After": "5"}
}


def _mapped_code(exc: BaseException, default: str) -> str:
    # Input problems carry their own code (ValidationError, CellOccupiedError); the
    # mapped default only covers exceptions that describe no specific meaning.
    # DBAPI exceptions carry their driver's `code` too, so only a registered code counts.
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code in CODE_MESSAGES else default


def _mapped_params(exc: BaseException) -> dict[str, Any] | None:
    params = getattr(exc, "params", None)
    return params if isinstance(params, dict) and params else None


def _make_mapped_handler(status_code: int, default_code: str):
    async def handler(request: Request, exc: BaseException) -> JSONResponse:
        code = _mapped_code(exc, default_code)
        params = _mapped_params(exc)
        # These mapped types never reach the 500 fallback, so the server-side
        # diagnostic they logged before the mapping has to be emitted here.
        # Client-input and normal-lookup outcomes (422/404) stay unlogged.
        # A conflict is a handled client outcome: keep it out of Sentry, whose
        # LoggingIntegration turns every ERROR log into an issue event.
        # An IntegrityError is an unexpected constraint violation, so its
        # exception (and constraint text) goes to the log.
        if code in {"conflict", "cell_item_occupied"}:
            logger.warning(
                f"{status_code} {code} (correlation_id={request_correlation_id(request)})",
                exc_info=exc if isinstance(exc, IntegrityError) else None,
            )
        elif code in {"hardware_io", "timeout"}:
            logger.error(
                f"{status_code} {code} (correlation_id={request_correlation_id(request)})",
                exc_info=exc,
            )
        return JSONResponse(
            status_code=status_code,
            content={"detail": client_detail(request, error_detail("", code, params))},
            headers=MAPPED_HEADERS.get(code, {}),
        )

    return handler


async def request_validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # FastAPI's own handler answers this with a raw list of field problems;
    # the shared serializer only has a dict form, so the structured problems
    # stay in the log and the client gets the code's sentence. Submitted values (a PIN, a
    # password) stay out of the log too: field path and problem only.
    problems = "; ".join(
        f"{'.'.join(str(part) for part in error.get('loc', ()))}: {error.get('msg', '')}"
        for error in exc.errors()
    )
    logger.warning(
        f"422 validation_failed: {problems} "
        f"(correlation_id={request_correlation_id(request)})",
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": client_detail(request, error_detail("", "validation_failed"))
        },
    )


def register_mapped_handlers(app: FastAPI) -> None:
    """Register the standardized HTTPException body and mapped exception handlers."""
    # Register on the Starlette base class: the router raises 404/405 as base
    # instances, and the MRO lookup then also covers FastAPI-subclass raises.
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    # FastAPI registers its own RequestValidationError handler at construction;
    # this replaces it so a failed pydantic validation becomes a standard
    # {message, code} body instead of a raw list of field problems.
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    for exc_type, status_code, code in MAPPED_EXCEPTIONS:
        app.add_exception_handler(exc_type, _make_mapped_handler(status_code, code))

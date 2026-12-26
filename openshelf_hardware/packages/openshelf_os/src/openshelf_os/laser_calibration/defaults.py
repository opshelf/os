"""Tuning constants for laser-aided calibration.

These values used to live in `robot.grid.scan` in `config.json`, where every machine
carried its own copy of the same number. They describe the scan algorithm, the shelf
fixtures and the scan plan rather than the individual machine, so they live here as
one source of truth and no longer appear in the persisted config.

What stays in `robot.grid.scan` is what genuinely differs per machine: the
laser-to-gripper offsets, the scan pose, the per-side XY corrections and wall-depth
z models, the scan bounds, and the handful of tuning values the fleet does not agree
on. See `docs/config-migrations.md`.
"""

from __future__ import annotations

# Laser depths below are true millimetres (schema 12; before it the laser read 10x small).
# Hole detection. The engagement holes are cut into the same shelf plates on every
# cabinet, so the expected size and the tolerances around it are design constants.
# How far a reading may sit from the wall depth and still count as wall. 20mm is the 2.0 the fleet
# ran on 10x-small readings, kept as is: a tray seen through a hole reads ~8mm behind the face and
# falls inside it (lb4a-4 F0:0, 2026-11-23).
WALL_LIKE_DEPTH_TOLERANCE_MM = 20.0
EXPECTED_HOLE_WIDTH_MM = 26.0
EXPECTED_HOLE_HEIGHT_MM = 30.0
HOLE_WIDTH_TOLERANCE_MM = 10.0
HOLE_HEIGHT_TOLERANCE_MM = 10.0
# An engagement hole measures 26mm or more across every scanned cell, while the joint between two
# shelf plates reads about 14mm and otherwise passes the width tolerance at a 2mm fine step
# (lb4a-4 back 3:7, 2026-10-22: 14.4mm accepted at the 14.0mm floor). Anything narrower is a gap,
# not a hole a gripper can catch.
MIN_DETECTED_HOLE_WIDTH_MM = 20.0
MIN_VERTICAL_WALL_COVERAGE_MM = 10.0
MIN_HORIZONTAL_WALL_COVERAGE_MM = 30.0

# Laser sampling per scan point.
LASER_SAMPLE_SETTLE_MS = 50
LASER_SAMPLES_PER_POINT = 3

# A moving pass reads the laser and then the encoder, so each depth is assigned to a position
# read a fixed interval later. The distance error is feed x latency: fitting that delay against
# hole-edge midpoints on lb4a-2 at 40mm/s and 79mm/s gives 42ms (mean residual <=0.03mm at both
# feeds; the per-hole scatter that remains is edge-detection noise, not delay). It scales with
# feed, so it is subtracted per sample from the measured velocity. Re-measure it per sensor with
# a stopped-vs-moving edge comparison before trusting the default, and store the result in
# `robot.grid.scan.flying_capture_latency_ms`; this is only the fallback when that is unset.
FLYING_CAPTURE_LATENCY_MS = 42.0

# A wall depth reading is turned into a gripper z offset by a per-machine model. The
# model records the tool geometry it was derived at; this is how far the live
# Z_EXTENSION_PLACE may drift before the model is refused as stale (stage drift is carried).
Z_OFFSET_MODEL_PARAM_TOLERANCE_MM = 0.2

# A taught constant (laser-to-gripper xy correction, depth constant) is recorded with the tool
# geometry it was taught at. A pinned value further than these from the live one is a changed pin:
# laser offset and scan-pose stage changes are carried into the constant exactly, the others are
# reported and the constant is applied as it is.
TAUGHT_ROTATION_TOLERANCE_DEG = 0.05
TAUGHT_GEOMETRY_TOLERANCE_MM = 0.01

# Matching one side's detections to the stored grid by position. A shelf pairs with the detected
# row whose mean y is nearest within the first (rows sit ~150mm apart), a cell with the nearest
# unused opening within the second, in 2D (under half the smallest ~52mm opening pitch).
GRID_MATCH_SHELF_WINDOW_MM = 60.0
GRID_MATCH_CELL_WINDOW_MM = 25.0

# A side keeps its layout - and with it every cell's size, status and stored item - when the scan
# adds, misses or moves (past the margin, raw) at most this many cells; more, and the side is being
# reconfigured: sizes, occupancy and the item locations are reset. Measured on the recorded runs:
# lb4a-6 standing still found one phantom opening in 2 of 6 runs and moved single cells up to
# 3.6mm; lb4a-9 after transport moved cells up to 6.0mm with one phantom.
LAYOUT_SAME_MAX_DISTURBED_CELLS = 2
LAYOUT_SAME_MAX_MOVE_MM = 10.0
# A matched cell this far from the side-wide shift is listed as a mover in the change report.
CHANGE_REPORT_MOVER_MM = 3.0
# A matched cell whose depth change differs this much from its shelf's median is listed in the
# change report. It asks for no decision: one cell's reading is not a shelf moving.
CHANGE_REPORT_DEPTH_OUTLIER_MM = 2.0

# Tray dimensions per shelf (tray_dimensions.py). Unlike the rest of this file these are lb4/lb4a
# cabinet and tray-template facts, not fleet-wide tuning: machines with other shelves keep
# robot.grid.scan.tray_dimensions_enabled off. Sources: lb4a cabinet CAD (Creo export 2026-07-07)
# and the LB4 configurable tray template.
# Board lip front face to the steel stop strip (lip 175.0, strip 334.0); caliper-checked sheet 1.5.
LB4_POCKET_DEPTH_MM = 159.0
# Template tray: magnet face past the rear wall, end walls (front + rear), side walls (both).
LB4_TRAY_MAGNET_PROUD_MM = 1.5
LB4_TRAY_END_WALLS_MM = 10.0
LB4_TRAY_SIDE_WALLS_MM = 7.5
# Hole pitch minus interior width: 9mm divider fin + 3.5mm play + the template's 7.5mm side walls.
LB4_SLOT_ALLOWANCE_MM = 20.0
# Boards sit on the side-frame hole grid; clearance = pitch - floor top to the next board's return.
LB4_BOARD_GRID_MM = 50.0
LB4_SHELF_CLEARANCE_LOSS_MM = 11.0
# Divider fin top = tray floor + 20 = hole centre - 5; X rows above it cross only tray faces.
LB4_FACE_ROW_MIN_ABOVE_HOLE_MM = -5.0
LB4_FACE_ROW_MAX_ABOVE_HOLE_MM = 8.0
# Vertical-line windows relative to the hole centre: lip flat face -33.9..-27.1, tray face flat
# below the hole bevel (-18) and above the bottom fillet.
LB4_LIP_WINDOW_MM = (-32.5, -28.0)
LB4_FACE_WINDOW_MM = (-23.0, -18.5)

# Z stall anchor probe: drive z down until the gripper pin stalls against the tray.
Z_STALL_PROBE_START_MM = 5.0
Z_STALL_PROBE_FAST_APPROACH_MM = 130.0
Z_STALL_PROBE_TARGET_MM = 180.0
Z_STALL_PROBE_STEP_MM = 0.5
Z_STALL_PROBE_RPM = 20
Z_STALL_PROBE_NO_PROGRESS_S = 0.25
Z_STALL_PROBE_TIMEOUT_S = 60.0

# The automatic angle and stage-extension calibrations are removed (rotation and shelf extension
# are set by hand with the reference cells). The constants below stay only because released
# migration v004 compares promoted config values against them.

# Promoted from robot.grid.scan.wall_depth_tolerance_mm in legacy laser units; replaced by
# WALL_LIKE_DEPTH_TOLERANCE_MM.
WALL_DEPTH_TOLERANCE_MM = 2.0

# Former beam-angle sweep x positions.
ANGLE_SWEEP_X_MIN_MM = 0.0
ANGLE_SWEEP_X_STEP_MM = 100.0
ANGLE_SWEEP_X_COUNT = 5

# Former stage-stall angle calibration sweep, probe and validation tuning.
STAGE_STALL_COARSE_MIN_DEG = 0.0
STAGE_STALL_COARSE_MAX_DEG = 5.5
STAGE_STALL_COARSE_STEP_DEG = 1.0
STAGE_STALL_COARSE_START_DEG = 4.5
STAGE_STALL_FINE_WINDOW_DEG = 1.5
STAGE_STALL_FINE_STEP_DEG = 0.25
# 0.0 means no fast approach: the probe starts directly at STAGE_STALL_START_MM.
STAGE_STALL_FAST_APPROACH_MM = 0.0
STAGE_STALL_VALIDATION_COUNT = 3
STAGE_STALL_VALIDATION_REPEATS = 3
STAGE_STALL_VALIDATION_RETRY_COUNT = 1
STAGE_STALL_COARSE_RETRY_COUNT = 1
STAGE_STALL_MIN_VALID_STAGE_POSITION_MM = 40.0
STAGE_STALL_VALIDATION_PLATEAU_TOLERANCE_MM = 0.75
STAGE_STALL_COARSE_VALIDATION_COUNT = 1
STAGE_STALL_VALIDATION_HIGH_SIDE_WINDOW_DEG = 0.75
STAGE_STALL_LOW_CONTACT_RETRY_COUNT = 1
STAGE_STALL_VALIDATION_MIN_VALID_SAMPLE_COUNT = 2
STAGE_STALL_PROBE_X_MM = 475.0
STAGE_STALL_START_MM = 3.0
# None means probe to the stage travel limit instead of a fixed target.
STAGE_STALL_TARGET_MM: float | None = None
STAGE_STALL_PROBE_STEP_MM = 0.5
STAGE_STALL_PROBE_RPM = 20
STAGE_STALL_FAST_APPROACH_MARGIN_MM = 2.0
STAGE_STALL_FAST_APPROACH_RPM = 20
STAGE_STALL_TIMEOUT_S = 30.0
STAGE_STALL_BACKOFF_MM = 8.0

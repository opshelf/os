"""A point moves between nested subassembly frames through every parent's offset and transform."""

import json
import math

import pytest
from openshelf_os.cherry_picker.assemblies.subassemblies import (
    IDENTITY,
    TUBE_TOP_OFFSET_MM,
    Labware,
    Shelf,
    Slot,
    Subassembly,
    SubassemblyName,
)
from openshelf_os.cherry_picker.assemblies.subassembly_manager import SubassemblyManager
from openshelf_os.cherry_picker.calibration.shelf_detection import (
    find_dividers,
    find_front_edge,
    fit_shelf,
)
from openshelf_os.cherry_picker.exceptions import CherryPickerRefusal
from openshelf_os.cherry_picker.models import (
    CherryPickerMotorName,
    GantryLaserCal,
    LaserSweep,
    RefusalCode,
    ShelfCal,
    ShelfFit,
)
from openshelf_os.laser_calibration.flying import FlyingScanSample

# Quarter turn about Z: this frame's X points along the parent's Y.
QUARTER_TURN = [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]


def labware(**fields) -> Labware:
    """A 4 x 6 rack, 18 mm pitch, A1 at its origin unless `fields` say otherwise."""
    rack = {
        "labware_name": "rack_24", "rows": 4, "columns": 6, "pitch": 18, "a1": (0, 0),
        "hole_depth": 5.0, "height": 10.0,
        "tube": {"name": "13mm tube", "diameter": 13.0, "height": 75.0},
    }
    return Labware(**{**rack, **fields})


def deck() -> tuple[Subassembly, Shelf, Labware]:
    """gripper > shelf > two slots (the first turned a quarter) > labware in the first."""
    gripper = Subassembly(name=SubassemblyName.GRIPPER)
    shelf = Shelf(x=100, y=50, z=10, num_slots=2, transform=IDENTITY)
    first = Slot(name=SubassemblyName.SLOT, id=1, x=20, z=5, transform=QUARTER_TURN)
    rack = labware(x=1, y=2, z=3)
    gripper.attach(shelf)
    shelf.attach(first)
    shelf.attach(Slot(name=SubassemblyName.SLOT, id=2, x=135, z=5))
    first.attach(rack)
    return gripper, shelf, rack


def test_a_labware_point_reaches_the_gripper_through_every_layer():
    gripper, _shelf, rack = deck()

    point = rack.transform_point((10, 0, 0), gripper)

    # labware -> slot (11, 2, 3); slot turned -> shelf (-2 + 20, 11, 8); shelf -> gripper
    assert point == pytest.approx((118, 61, 18))


def test_a_point_comes_back_to_where_it_started():
    gripper, _shelf, rack = deck()

    there = rack.transform_point((7, -3, 4), gripper)

    assert gripper.transform_point(there, rack) == pytest.approx((7, -3, 4))


def test_two_slots_of_one_kind_keep_their_own_frames():
    # Frames are found by parent link, not by name, so a second slot is not mistaken for the first.
    gripper, shelf, _rack = deck()
    first, second = shelf.slots

    assert first.transform_point((0, 0, 0), gripper) == pytest.approx((120, 50, 15))
    assert second.transform_point((0, 0, 0), gripper) == pytest.approx((235, 50, 15))


def test_frames_in_separate_trees_are_refused():
    gripper, _shelf, _rack = deck()
    stray = labware()

    with pytest.raises(ValueError, match="share no common"):
        stray.transform_point((0, 0, 0), gripper)


def test_attach_refuses_a_part_that_cannot_go_there():
    gripper, shelf, rack = deck()
    first, second = shelf.slots

    with pytest.raises(ValueError, match="already placed"):
        second.attach(rack)
    with pytest.raises(ValueError, match="would loop"):
        first.attach(gripper)
    with pytest.raises(ValueError, match="already holds"):
        first.attach(labware())
    with pytest.raises(ValueError, match="room for only 2"):
        shelf.attach(Slot(name=SubassemblyName.SLOT, id=3))


@pytest.mark.parametrize("transform", [[[1, 0], [0, 1]], [[1, 0, 0], [2, 0, 0], [0, 0, 1]]])
def test_a_transform_that_is_not_an_invertible_3x3_is_refused(transform):
    with pytest.raises(ValueError):
        Subassembly(name=SubassemblyName.SLOT, transform=transform)


def test_a_new_shelf_is_laid_out_saved_and_read_back(tmp_path):
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    calibrated.mkdir()
    (calibrated / "laser.json").write_text(json.dumps({"name": "laser", "x": 2.0}))
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())

    manager = SubassemblyManager(calibrated, defaults)

    subassemblies = manager.subassemblies
    gripper, laser = subassemblies[SubassemblyName.GRIPPER], subassemblies[SubassemblyName.LASER]
    shelf = subassemblies[SubassemblyName.SHELF]
    assert laser.parent is gripper and shelf.parent is laser
    # No shelf.json yet: 4 default slots 115 mm apart along the shelf's Y, which is the laser's
    # -X; slot -> shelf -> laser -> gripper (+2 in X).
    origins = [slot.transform_point((0, 0, 0), gripper) for slot in shelf.slots]
    assert origins == [pytest.approx((2 - n * 115, 0, 0)) for n in range(4)]
    assert manager.labware["labware_rack_24"].rows == 4

    # The saved file, not num_slots, is what the next call builds the slots from.
    saved = json.loads((calibrated / "shelf.json").read_text())
    saved["slots"][1]["y"] = 120.0
    (calibrated / "shelf.json").write_text(json.dumps(saved))

    shelf = SubassemblyManager(calibrated, defaults).subassemblies[SubassemblyName.SHELF]

    assert [slot.id for slot in shelf.slots] == [1, 2, 3, 4]
    assert shelf.slots[1].y == 120.0 and shelf.slots[1].parent is shelf


def test_placed_switched_and_removed_labware_survives_a_reload(tmp_path, monkeypatch):
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware(x=1.0).model_dump_json())
    (defaults / "labware_rack_96.json").write_text(labware(labware_name="rack_96", rows=8, columns=12, pitch=9).model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)

    # a definition in the calibrated folder is read in place of the default of its name
    (calibrated / "labware_rack_96.json").write_text(
        labware(labware_name="rack_96", rows=8, columns=12, pitch=9, x=2.0).model_dump_json()
    )
    manager = SubassemblyManager(calibrated, defaults)
    assert manager.labware["labware_rack_96"].x == 2.0

    placed = manager.add_labware("labware_rack_24", slot_id=2)

    assert placed is not manager.labware["labware_rack_24"]  # a copy: the definition stays free
    reloaded = SubassemblyManager(calibrated, defaults)
    rack = reloaded.shelf.slot_from_id(2).labware
    gripper = reloaded.subassemblies[SubassemblyName.GRIPPER]
    # rack origin (x +1) in slot 2 (y +115) -> shelf (1, 115) -> laser and gripper (-115, -1)
    assert rack.rows == 4 and rack.transform_point((0, 0, 0), gripper) == pytest.approx((-115, -1, 0))

    # A switch whose save fails leaves the old rack in the slot; one that saves replaces it.
    def disk_full(_shelf):
        raise OSError("No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(reloaded, "write_shelf", disk_full)
        with pytest.raises(OSError):
            reloaded.add_labware("labware_rack_96", slot_id=2, replace=True)
    assert reloaded.shelf.slot_from_id(2).labware is rack
    reloaded.add_labware("labware_rack_96", slot_id=2, replace=True)
    switched = reloaded.shelf.slot_from_id(2).labware
    # Every well starts occupied (1). One marked empty (0) stays so through a save and reload,
    # and the rack still names the definition it was placed from.
    assert switched.occupancy_grid == [[1] * 12 for _ in range(8)]
    reloaded.set_well_occupied(2, "B4", occupied=False)
    reloaded = SubassemblyManager(calibrated, defaults)
    assert reloaded.shelf.slot_from_id(2).labware.occupancy_grid[1][3] == 0
    assert reloaded.labware_key(reloaded.shelf.slot_from_id(2).labware) == "labware_rack_96"

    reloaded.remove_labware(2)

    assert not SubassemblyManager(calibrated, defaults).shelf.slot_from_id(2).is_occupied


def test_a_well_name_gives_its_position_from_a1():
    rack = labware(a1=(10, 20))

    assert rack.well_position("A1") == (10, 20)
    assert rack.well_position("b4") == (10 + 3 * 18, 20 + 18)  # row B along Y, column 4 along X


@pytest.mark.parametrize("well", ["E1", "A7", "A0", "1A", "AA1", "A"])
def test_a_well_outside_the_labware_or_misnamed_is_refused(well):
    rack = labware()

    with pytest.raises(ValueError):
        rack.well_position(well)


def test_a_laser_calibration_moves_the_shelf_with_it_and_survives_a_reload(tmp_path):
    # The laser is moved in place: a new laser object would leave the shelf hanging off the
    # old one, and well targets would silently ignore the calibration.
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)
    manager.add_labware("labware_rack_24", slot_id=1)
    laser = manager.laser
    before = manager.well_target(1, "A1")
    # gripper touches the mark at Z 75; the laser reads 90 there. The laser is at a fixed
    # height, so the gantry's Z at the laser step (10) must not enter the offset.
    cal = GantryLaserCal(gantry=(10.0, 20.0, 75.0), laser=(40.0, 25.0, 10.0), laser_reading_mm=90.0)

    assert manager.calibrate_laser(cal) == (-30.0, -5.0, -15.0)

    assert manager.shelf.parent is laser
    assert manager.well_target(1, "A1") == pytest.approx((before[0] - 30, before[1] - 5, before[2] - 15))
    # a reading of 65 is a surface 25 mm above the mark: the gripper touches it at Z 50
    assert manager.laser_target(0.0, 0.0, 65.0) == pytest.approx((-30.0, -5.0, 50.0))
    reloaded = SubassemblyManager(calibrated, defaults)
    assert (reloaded.laser.x, reloaded.laser.y, reloaded.laser.z) == (-30.0, -5.0, -15.0)


def sweep_over(axis: CherryPickerMotorName, start_mm: float, depth_at) -> LaserSweep:
    """A sweep from `start_mm` down to 0 every 0.5 mm, reading `depth_at(position)`."""
    positions = [start_mm - 0.5 * step for step in range(int(start_mm * 2) + 1)]
    samples = [
        FlyingScanSample(position_mm=p, depth_mm=depth_at(p), elapsed_s=i * 0.05, depth_position_mm=p)
        for i, p in enumerate(positions)
    ]
    return LaserSweep(
        axis=axis, fixed_mm=0.0, start_mm=start_mm, end_mm=0.0, rpm=15, capture_latency_s=0.0,
        samples=samples, dropped_slow_reads=0, failed_reads=0, duration_s=1.0,
    )


def test_the_sweeps_turn_the_shelf_by_its_front_edge_and_lay_the_slots_along_it(tmp_path):
    # A shelf turned 0.5 degrees off the gantry's -X, its origin (the first divider's falling
    # face, where the reading increases off its top onto the floor, on the front edge) at
    # laser (540.3, 150.2). Past the front edge and the first divider's rising face the laser
    # sees nothing in range, so the edge and that rising face are bounded by no reading at
    # all. Five 9 mm dividers 115 mm apart, each ending at its falling face, make four slots.
    origin, pitch, turn = (540.3, 150.2), 115.0, math.radians(0.5)
    shelf_y = (-math.cos(turn), -math.sin(turn))  # the front edge, towards lower gantry X
    shelf_x = (math.sin(turn), -math.cos(turn))  # into the shelf, towards lower gantry Y

    def on_shelf(x_mm, y_mm):
        """Where laser (x, y) is in the shelf's frame."""
        dx, dy = x_mm - origin[0], y_mm - origin[1]
        return dx * shelf_x[0] + dy * shelf_x[1], dx * shelf_y[0] + dy * shelf_y[1]

    def reading(x_mm, y_mm):
        across, along = on_shelf(x_mm, y_mm)
        if across < 0 or along < -9:
            return None
        return 90.0 if any(n * pitch - 9 <= along <= n * pitch for n in range(5)) else 100.0

    cal = ShelfCal()
    for line, x_mm in enumerate((100.0, 200.0, 300.0, 400.0, 500.0)):
        sweep = sweep_over(CherryPickerMotorName.Y, 200.0, lambda y, x_mm=x_mm: reading(x_mm, y))
        cal.edge_lines[line] = find_front_edge(sweep, x_mm)
    for line, y_mm in enumerate((20.0, 120.0)):
        sweep = sweep_over(CherryPickerMotorName.X, 600.0, lambda x, y_mm=y_mm: reading(x, y_mm))
        cal.divider_lines[line] = find_dividers(sweep, y_mm)

    fit = fit_shelf(cal)

    assert fit.rotation_deg == pytest.approx(0.5, abs=0.02)
    assert (fit.x_mm, fit.y_mm, fit.num_slots) == (pytest.approx(540.3, abs=0.3), pytest.approx(150.2, abs=0.3), 4)
    assert fit.pitch_mm == pytest.approx(pitch, abs=0.2)
    assert fit.widths_ok and fit.floor_mm == 100.0

    # Saved, each slot starts on its divider's falling face where it meets the front edge,
    # and the turn survives a reload.
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    manager = SubassemblyManager(tmp_path / "calibrated", defaults)
    manager.calibrate_shelf(fit)
    for placed in (manager, SubassemblyManager(tmp_path / "calibrated", defaults)):
        slot_3 = placed.shelf.slot_from_id(3).transform_point((0.0, 0.0, 0.0), placed.laser)
        expected = (origin[0] + 2 * pitch * shelf_y[0], origin[1] + 2 * pitch * shelf_y[1])
        assert slot_3[:2] == pytest.approx(expected, abs=0.4)
    saved = json.loads((tmp_path / "calibrated" / "shelf_cal.json").read_text())
    assert (saved["x_mm"], saved["y_mm"], saved["rotation"]) == (fit.x_mm, fit.y_mm, fit.rotation)

    cal.divider_lines[1] = find_dividers(
        sweep_over(CherryPickerMotorName.X, 600.0, lambda x: 90.0 if 425.3 - 9 <= x <= 425.3 else 100.0), 120.0
    )
    with pytest.raises(CherryPickerRefusal) as refused:  # the lines disagree on the count
        fit_shelf(cal)
    assert refused.value.code == RefusalCode.SHELF_CALIBRATION_INCOMPLETE


def shelf_fit(**fields) -> ShelfFit:
    """A fit placing the shelf at (30, -5) with three slots 110 mm apart, unless `fields` say otherwise."""
    fit = {
        "x_mm": 30.0, "y_mm": -5.0, "rotation_deg": 0.0, "rotation": [[1.0, 0.0], [0.0, 1.0]],
        "num_slots": 3, "pitch_mm": 110.0, "residuals_mm": [0.0] * 4, "floor_mm": 100.0,
        "edge_residual_mm": 0.0, "line_spread_mm": 0.0, "divider_skew_deg": None, "widths_ok": True,
    }
    return ShelfFit(**{**fit, **fields})


def test_a_shelf_calibration_keeps_placed_labware_sets_the_floor_and_survives_a_reload(tmp_path, monkeypatch):
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)
    rack = manager.add_labware("labware_rack_24", slot_id=2)
    before = manager.well_target(2, "A1")
    saved = (calibrated / "shelf.json").read_text()

    def disk_full(_shelf):
        raise OSError("No space left on device")

    # a failed save puts back all four slots, the rack in its own: none is left half-moved
    with monkeypatch.context() as patched:
        patched.setattr(manager, "write_shelf", disk_full)
        with pytest.raises(OSError):
            manager.calibrate_shelf(shelf_fit())
    assert [(slot.id, slot.y) for slot in manager.shelf.slots] == [(n, (n - 1) * 115.0) for n in (1, 2, 3, 4)]
    assert manager.shelf.slot_from_id(2).labware is rack
    assert manager.well_target(2, "A1") == pytest.approx(before)
    assert (calibrated / "shelf.json").read_text() == saved

    manager.calibrate_shelf(shelf_fit())

    # slot 2 moves from shelf Y 115 at the shelf origin (0, 0) to shelf Y 110 at (30, -5);
    # shelf Y is the laser's -X, so X gains 30 + 5 and Y loses 5. The shelf's Z goes to the
    # floor reading, 100, and the tube top stands its 80 mm (10 - 5 + 75) above it: the laser
    # reads it at 20, which the uncalibrated laser (no offset) puts at gripper Z 20.
    assert manager.well_target(2, "A1") == pytest.approx((before[0] + 35, before[1] - 5, 100.0 - 80.0))
    # a pick or place stops TUBE_TOP_OFFSET_MM above the tube top: higher is less gripper Z
    assert manager.well_target(2, "A1", grip=True) == pytest.approx(
        (before[0] + 35, before[1] - 5, 100.0 - 80.0 - TUBE_TOP_OFFSET_MM)
    )
    assert manager.shelf.slot_from_id(2).labware is rack
    assert [(slot.id, slot.y) for slot in manager.shelf.slots] == [(1, 0.0), (2, 110.0), (3, 220.0)]
    reloaded = SubassemblyManager(calibrated, defaults)
    assert reloaded.well_target(2, "A1") == pytest.approx(manager.well_target(2, "A1"))
    saved = (calibrated / "shelf.json").read_text()

    with pytest.raises(CherryPickerRefusal) as refused:  # slot 2 holds the rack
        manager.calibrate_shelf(shelf_fit(num_slots=1, x_mm=0.0))

    assert refused.value.code == RefusalCode.SLOT_OCCUPIED
    assert manager.shelf.x == 30.0 and len(manager.shelf.slots) == 3
    assert (calibrated / "shelf.json").read_text() == saved


def test_the_next_well_is_the_first_in_reading_order_and_none_left_is_refused(tmp_path):
    # A pick or place with no well named takes the next one; a wrong pick would grab at an
    # empty hole, a wrong place would drop a tube onto another.
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)
    manager.add_labware("labware_rack_24", slot_id=1)
    manager.set_well_occupied(1, "A1", occupied=False)

    assert manager.next_well(1, occupied=True) == "A2"
    assert manager.next_well(1, occupied=False) == "A1"

    rack = manager.labware_in(1)
    for cell, code in ((0, RefusalCode.LABWARE_EMPTY), (1, RefusalCode.LABWARE_FULL)):
        rack.occupancy_grid = [[cell] * rack.columns for _ in range(rack.rows)]
        with pytest.raises(CherryPickerRefusal) as refusal:
            manager.next_well(1, occupied=code is RefusalCode.LABWARE_EMPTY)
        assert refusal.value.code is code


def test_marking_a_labware_full_or_empty_sets_every_well_and_is_saved(tmp_path):
    # The cherry pick test starts from a full source and an empty destination; a grid
    # left half marked, or not saved, would send picks to empty holes after a restart.
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)
    manager.add_labware("labware_rack_24", slot_id=1)
    manager.set_well_occupied(1, "A1", occupied=False)

    for occupied in (True, False):
        manager.set_labware_occupied(1, occupied)
        grid = SubassemblyManager(calibrated, defaults).labware_in(1).occupancy_grid
        assert {cell for row in grid for cell in row} == {int(occupied)}


def test_a_shelf_saved_before_labware_names_still_loads(tmp_path):
    # A shelf.json written before labware had a labware_name must not stop the cherry picker
    # (and the robot with it) from starting: the name comes from the one definition of that
    # shape, the saved geometry is kept, and labware no definition fits leaves its slot empty.
    calibrated, defaults = tmp_path / "calibrated", tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "labware_rack_24.json").write_text(labware().model_dump_json())
    manager = SubassemblyManager(calibrated, defaults)
    manager.add_labware("labware_rack_24", slot_id=1)
    manager.add_labware("labware_rack_24", slot_id=2)
    saved = json.loads((calibrated / "shelf.json").read_text())
    for slot in saved["slots"][:2]:
        del slot["labware"]["labware_name"]
        slot["labware"]["tube"]["diameter"] = 15.4  # the definition changed after placing
    saved["slots"][1]["labware"]["rows"] = 8  # no definition has this shape
    (calibrated / "shelf.json").write_text(json.dumps(saved))

    reloaded = SubassemblyManager(calibrated, defaults)

    first = reloaded.labware_in(1)
    assert first.labware_name == "rack_24" and first.tube.diameter == 15.4
    assert reloaded.shelf.slot_from_id(2).labware is None

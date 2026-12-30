"""Tray dims written into the grid decide what the kiosk offers and where items are stored: an
overstated dim stores items into trays they do not fit."""

from types import SimpleNamespace

from openshelf_os.laser_calibration import tray_dimensions as td
from openshelf_os.laser_calibration.shelf_scout import ShelfSurfaceEdge
from openshelf_os.storage import (
    CalibrationCoordinate,
    Cell,
    CellStatus,
    Dimensions,
    Shelf,
    StorageModuleSide,
)

LIP_DEPTH = 100.0
FACE_DEPTH = 102.5  # a seated template tray: 159 - 155 - 1.5 behind the lip


def _vertical_line(label: str, x: float, hole_y: float, step: float) -> td.FlownLine:
    samples = []
    for i in range(41):
        y = hole_y - 40.0 + i
        rel = y - hole_y
        if -34.0 <= rel <= -27.0:
            depth = LIP_DEPTH
        elif -24.5 <= rel <= -17.0:
            depth = LIP_DEPTH + step
        else:
            depth = 0.0
        samples.append((y, depth))
    return td.FlownLine(label=label, axis="y", fixed_mm=x, samples=tuple(samples))


def _x_row(
    label: str,
    row_y: float,
    centers: list[float],
    outer_width: float,
    dropout_at: float | None = None,
    no_samples: tuple[float, float] | None = None,
):
    samples = []
    x = 0.0
    while x <= 600.0:
        depth = 0.0
        for cx in centers:
            if 13.0 <= abs(x - cx) <= outer_width / 2.0:
                depth = FACE_DEPTH
        if dropout_at is not None and abs(x - dropout_at) < 0.6:
            depth = 0.0
        if no_samples is None or not no_samples[0] <= x <= no_samples[1]:
            samples.append((round(x, 2), depth))
        x += 0.5
    return td.FlownLine(label=label, axis="x", fixed_mm=row_y, samples=tuple(samples))


def _analysis(shelves: dict[int, tuple[float, list[float]]]) -> SimpleNamespace:
    return SimpleNamespace(
        shelves=[
            SimpleNamespace(
                shelf_idx=idx,
                cells=[
                    SimpleNamespace(cell_idx=i, center_x_mm=x, center_y_mm=y)
                    for i, x in enumerate(xs)
                ],
            )
            for idx, (y, xs) in shelves.items()
        ]
    )


def _edges(
    *observed: float, seeded: tuple[float, ...] = ()
) -> list[ShelfSurfaceEdge]:
    return sorted(
        [ShelfSurfaceEdge(x_mm=0.0, y_mm=y, seeded=False) for y in observed]
        + [ShelfSurfaceEdge(x_mm=0.0, y_mm=y, seeded=True) for y in seeded],
        key=lambda edge: edge.y_mm,
    )


def test_height_is_not_written_across_a_board_without_detected_cells() -> None:
    """lb4-2 8ca20b0b: two boards between holes 41 and 690 had no detected cells; hole pitch alone
    wrote 635 mm of clearance over a 235 mm shelf."""
    analysis = _analysis({0: (41.4, [100.0]), 1: (689.9, [100.0]), 2: (837.8, [100.0])})
    measured = td.measure_side(
        analysis,
        {},
        _edges(297.0, 495.0, 649.0, 795.0, seeded=(0.0,)),
        measure_height=True,
    )
    by_idx = {m.analysis_shelf_idx: m for m in measured}

    assert by_idx[0].height_mm is None
    assert "height_board_edges_between=3" in by_idx[0].flags
    assert by_idx[1].height_mm == 135.0
    # No board seen above the top row: its clearance is the operator's.
    assert by_idx[2].height_mm is None and by_idx[2].height_source == "manual"


def test_an_empty_boards_edge_is_not_taken_for_the_shelf_above() -> None:
    """Rows 300 mm apart with an empty board between them: if the scout sees only the empty
    board's edge, one edge lies between the rows and the pitch alone would give 285 mm."""
    analysis = _analysis({0: (41.0, [100.0]), 1: (341.0, [100.0])})
    [lower, _] = td.measure_side(
        analysis, {}, _edges(199.0, 491.0), measure_height=True
    )

    assert lower.height_mm is None
    assert "height_edge_not_under_shelf" in lower.flags


def test_top_shelf_height_needs_two_observed_board_edges() -> None:
    analysis = _analysis({0: (41.0, [100.0]), 1: (241.0, [100.0])})
    seen = td.measure_side(analysis, {}, _edges(199.0, 349.0), measure_height=True)
    seeded_only = td.measure_side(
        analysis, {}, _edges(199.0, seeded=(349.0,)), measure_height=True
    )

    assert seen[1].height_mm == 135.0 and seen[1].height_source == "measured"
    assert seeded_only[1].height_mm is None and seeded_only[1].height_source == "manual"


def test_an_unseated_tray_never_raises_the_written_length() -> None:
    """A tray pulled forward sits nearer the lip and reads a smaller step, i.e. a longer tray."""
    xs = [100.0, 200.0, 300.0, 400.0]
    steps = [2.5, 2.6, 2.4, -0.5]
    lines = {
        f"fine_{i}_v": _vertical_line(f"fine_{i}_v_seek_flying", x, 300.0, s)
        for i, (x, s) in enumerate(zip(xs, steps))
    }
    [shelf] = td.measure_side(
        _analysis({0: (300.0, xs)}), lines, [], measure_height=False
    )

    assert shelf.step_mm == 2.5
    assert shelf.length_mm == 145.0
    assert "length_unseated_trays_dropped=1" in shelf.flags

    # Two trays that disagree cannot say which one is seated: nothing is written.
    assert td.shelf_step([7.5, 4.5]) == (None, ["length_two_trays_disagree"])

    # Most trays pulled forward: the median lands on them, so nothing is dropped. Steps 4.5 would
    # write 145 for a tray that is 140 (step 7.5): no step, the stored length stays.
    assert td.shelf_step([7.5, 4.5, 4.5]) == (None, ["length_trays_disagree"])


def test_a_flush_tray_writes_neither_length_nor_width() -> None:
    """Under 0.5 mm behind the lip the tray is not a template tray (OSCAR 159) or is pulled out:
    the template wall constants do not apply to either axis."""
    xs = [100.0, 205.0, 310.0]
    lines = {
        f"v{i}": _vertical_line(f"fine_{i}_v_seek_flying", x, 300.0, 0.2)
        for i, x in enumerate(xs)
    }
    lines["row"] = _x_row("shelf_1_offset_3", 302.0, xs, 92.5)
    [shelf] = td.measure_side(
        _analysis({0: (300.0, xs)}), lines, [], measure_height=False
    )

    assert shelf.length_mm is None and shelf.width_mm is None
    assert "non_template_tray" in shelf.flags

    # Every tray proud of the lip but standing unevenly: the trays disagree, yet the largest step
    # is still under the limit, so the shelf is non-template and gets no width either.
    for i, step in enumerate([-1.5, -5.0, -5.0]):
        lines[f"v{i}"] = _vertical_line(f"fine_{i}_v_seek_flying", xs[i], 300.0, step)
    [shelf] = td.measure_side(
        _analysis({0: (300.0, xs)}), lines, [], measure_height=False
    )

    assert shelf.length_mm is None and shelf.width_mm is None
    assert "length_trays_disagree" in shelf.flags
    assert "non_template_tray" in shelf.flags


def test_width_bridges_a_laser_dropout_but_ends_at_the_tray_gap() -> None:
    xs = [100.0, 205.0, 310.0]
    rows = {"row": _x_row("shelf_1_offset_3", 302.0, xs, 92.5, dropout_at=140.0)}
    [shelf] = td.measure_side(
        _analysis({0: (300.0, xs)}), rows, [], measure_height=False
    )

    assert abs(shelf.face_span_mm - 92.5) < 1.0
    assert shelf.width_mm == 85.0

    # No samples over the 12.5 mm gap between the first two trays: the walk would go on through
    # the neighbour's face and read two trays as one. Those edges are not seen, so only the third
    # tray gives a span.
    rows = {"row": _x_row("shelf_1_offset_3", 302.0, xs, 92.5, no_samples=(146.5, 158.5))}
    [shelf] = td.measure_side(
        _analysis({0: (300.0, xs)}), rows, [], measure_height=False
    )

    assert abs(shelf.face_span_mm - 92.5) < 1.0
    assert shelf.width_mm == 85.0


def _cell(idx: int, *, calibrated: bool = True) -> Cell:
    point = (
        CalibrationCoordinate(x=100.0 * (idx + 1), y=300.0, s=0, z_offset=5.0)
        if calibrated
        else None
    )
    return Cell(
        cell_idx=idx,
        status=CellStatus.AVAILABLE,
        item=None,
        calibration_point=point,
        dimensions=Dimensions(length=0.0, width=0.0, height=0.0),
    )


def test_depth_writes_off_keeps_length_and_placeholders_are_left_alone() -> None:
    """Until the machine family passed the workshop check, length is reported, not written; a
    zero length keeps a re-laid-out shelf hidden in the kiosk until it is sized by hand."""
    shelf = Shelf(shelf_idx=4, cells=[_cell(0), _cell(1, calibrated=False)])
    measurement = td.ShelfMeasurement(
        analysis_shelf_idx=0,
        hole_y_mm=300.0,
        tray_count=1,
        width_mm=85.0,
        height_mm=135.0,
        length_mm=145.0,
        step_mm=2.5,
    )
    [row] = td.apply_measurements(
        side=StorageModuleSide.FRONT,
        shelves=[shelf],
        measurements=[measurement],
        shelf_map={0: 4},
        write_length=False,
        skip_unsized=False,
    )

    assert shelf.cells[0].dimensions == Dimensions(length=0.0, width=85.0, height=135.0)
    assert shelf.cells[1].dimensions == Dimensions(length=0.0, width=0.0, height=0.0)
    assert row.applied == ["width", "height"]
    assert "length_report_only" in row.flags


def test_round5_is_half_up() -> None:
    assert td.round5(142.5) == 145.0
    assert td.round5(142.49) == 140.0

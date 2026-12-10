import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import openshelf_os.laser_calibration.shelf_scan as shelf_scan_module
import pytest
from openshelf_os.config.laser_scan import LaserScanConfig
from openshelf_os.laser_calibration.core import build_axis_positions
from openshelf_os.laser_calibration.flying import (
	FlyingScanSample,
	bin_samples_to_positions,
	resolve_shelf_edges_from_line,
)
from openshelf_os.laser_calibration.scan import ScanBounds
from openshelf_os.laser_calibration.shelf_scan import capture_shelf_candidates
from openshelf_os.laser_calibration.shelf_scout import (
	SHELF_SCOUT_STEP_MM,
	filter_shelf_edges,
)
from openshelf_os.storage import StorageModuleSide

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'front-shelf-scout-columns.json').read_text())
SCOUT_Y_MAX_MM = 1165.0
SCOUT_Y_POSITIONS = list(reversed(build_axis_positions(0.0, SCOUT_Y_MAX_MM, SHELF_SCOUT_STEP_MM)))


async def _scout_edges(depth_values: list[float | None], post_edge_skip_mm: float) -> list[float]:
	async def didResample(y_mm: float) -> float:
		return 0.0

	edges = await resolve_shelf_edges_from_line(
		x_mm=950.0,
		y_positions=SCOUT_Y_POSITIONS,
		depth_values=list(depth_values),
		resample_depth=didResample,
		post_edge_skip_mm=post_edge_skip_mm,
	)
	return [edge.y_mm for edge in filter_shelf_edges(edges=edges, y_max_mm=SCOUT_Y_MAX_MM)]


# lb4-2 front 2026-12-09: at x=950 the 447 and 247 shelves show wall, a 27-29mm opening, then face
# and brim; the walk put them at 495 and 297, whose probe rows hit solid face. Skip 80 is the
# device's config, 40 the default (it found both edges, the false one alongside). The shifted
# binning lands no-return slivers inside tall faces on their own bins (533, 1001.6, 821.7, 63).
@pytest.mark.asyncio
@pytest.mark.parametrize('post_edge_skip_mm', [80.0, 40.0])
@pytest.mark.parametrize('bin_shift_mm', [0.0, -0.5, 0.75])
async def test_scout_puts_the_edge_under_a_tray_opening_at_the_brim(
	post_edge_skip_mm: float,
	bin_shift_mm: float,
) -> None:
	samples = [
		FlyingScanSample(position_mm=position_mm + bin_shift_mm, depth_mm=depth_mm, elapsed_s=0.0)
		for position_mm, depth_mm in FIXTURE['lb4_2_samples']
	]
	depth_values = bin_samples_to_positions(samples=samples, positions=SCOUT_Y_POSITIONS)

	edges = await _scout_edges(depth_values, post_edge_skip_mm)

	assert edges == pytest.approx([1047.0, 947.0, 795.0, 649.0, 447.0, 247.0, -3.0], abs=SHELF_SCOUT_STEP_MM)


@pytest.mark.asyncio
@pytest.mark.parametrize('post_edge_skip_mm', [80.0, 40.0])
async def test_scout_keeps_the_edges_of_a_column_without_openings(post_edge_skip_mm: float) -> None:
	edges = await _scout_edges(FIXTURE['lb4a_4_column'], post_edge_skip_mm)

	assert edges == [1051.0, 849.0, 751.0, 601.0, 451.0, 299.0, 147.0, 1.0]


# lb4-2's 247-shelf tray (10mm wall, 29mm opening, 19mm face and brim) under lb4a-4's 866-858 brim
# at its 100mm pitch: the 37mm gap under that brim is opening-sized, but the short wall below it
# is followed by the tray's own opening, not the space under a shelf.
@pytest.mark.asyncio
@pytest.mark.parametrize('post_edge_skip_mm', [80.0, 40.0, 0.0])
async def test_scout_keeps_a_brim_whose_tray_below_starts_with_a_short_wall(post_edge_skip_mm: float) -> None:
	material_mm = [(866.0, 858.0), (819.0, 809.0), (779.0, 760.0)]
	depth_values = [
		100.0 if any(bottom_mm <= y_mm <= top_mm for top_mm, bottom_mm in material_mm) else 0.0
		for y_mm in SCOUT_Y_POSITIONS
	]

	edges = await _scout_edges(depth_values, post_edge_skip_mm)

	assert edges == [849.0, 751.0]


@pytest.mark.asyncio
async def test_capture_shelf_candidates_reports_a_shelf_whose_probe_rows_find_no_hole(tmp_path: Path) -> None:
	bounds = ScanBounds(x_min=0.0, x_max=200.0, y_min=0.0, y_max=1000.0)
	hole_shelf_y_mm = 500.0

	async def didFlyLine(tool, *, positions, fixed_mm, **kwargs):
		values = [100.0 for _ in positions]

		if fixed_mm > hole_shelf_y_mm:
			for idx, x_mm in enumerate(positions):
				if 80.0 <= x_mm <= 104.0:
					values[idx] = 0.0

		return values, SimpleNamespace()

	status_lines: list[str] = []
	recorder = SimpleNamespace(run_dir=tmp_path, coarse_depth_path=tmp_path / 'coarse_depth.npy')

	with (
		patch.object(shelf_scan_module, 'scan_line_positions_flying', side_effect=didFlyLine),
		patch.object(shelf_scan_module, 'write_flying_line_samples'),
		patch.object(shelf_scan_module, 'persist_scan_progress'),
		patch.object(shelf_scan_module, 'print_status', side_effect=status_lines.append),
	):
		_, _, candidates, edges = await capture_shelf_candidates(
			SimpleNamespace(gantry_wait=AsyncMock()),
			side=StorageModuleSide.FRONT,
			bounds=bounds,
			settle_ms=0,
			samples_per_point=1,
			scan_config=LaserScanConfig(),
			recorder=recorder,
			shelf_scout_only=False,
			known_shelf_edge_y=[hole_shelf_y_mm, 300.0],
		)

	assert len(candidates) > 0
	assert [edge.candidate_count for edge in edges] == [3, 0]
	assert 'shelf_without_candidates shelf=2/2 y=300.00' in status_lines

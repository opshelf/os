<script lang="ts">
	import type { CherryPickerLaserSweepSample } from '$lib/api';
	import { t } from '$lib/i18n.svelte';

	// One laser sweep as a line: laser distance against where the beam was. Distance grows
	// downward, as it does on the robot, so a divider standing proud of the shelf is a bump up.
	// A stretch where the laser saw nothing in range is a gap, shaded gray. `marks` are positions
	// the detection found (an edge, a divider face), drawn as dashed lines.
	let {
		samples,
		marks = []
	}: { samples: CherryPickerLaserSweepSample[]; marks?: number[] } = $props();

	const WIDTH = 720;
	const HEIGHT = 260;
	const MARGIN = { top: 12, right: 16, bottom: 36, left: 52 };
	const PLOT_W = WIDTH - MARGIN.left - MARGIN.right;
	const PLOT_H = HEIGHT - MARGIN.top - MARGIN.bottom;
	const TICKS_X = 6;
	const TICKS_Y = 4;

	// sorted by beam position, so the line runs left to right whichever way the axis flew
	const ordered = $derived([...samples].sort((a, b) => a.beam_position_mm - b.beam_position_mm));
	const readings = $derived(ordered.filter((sample) => sample.depth_mm !== null));

	const xDomain = $derived.by((): [number, number] => {
		if (ordered.length === 0) {
			return [0, 1];
		}
		const first = ordered[0].beam_position_mm;
		const last = ordered[ordered.length - 1].beam_position_mm;
		return first === last ? [first - 1, last + 1] : [first, last];
	});

	const yDomain = $derived.by((): [number, number] => {
		if (readings.length === 0) {
			return [0, 1];
		}
		const depths = readings.map((sample) => sample.depth_mm as number);
		const low = Math.min(...depths);
		const high = Math.max(...depths);
		const pad = Math.max(1, (high - low) * 0.1);
		return [low - pad, high + pad];
	});

	function xOf(positionMm: number): number {
		const [low, high] = xDomain;
		return MARGIN.left + ((positionMm - low) / (high - low)) * PLOT_W;
	}

	// nearer (smaller distance) is higher
	function yOf(depthMm: number): number {
		const [low, high] = yDomain;
		return MARGIN.top + ((depthMm - low) / (high - low)) * PLOT_H;
	}

	// round values inside the domain, about `count` steps apart: steps of 1, 2 or 5 times a power of 10
	function ticks(domain: [number, number], count: number): number[] {
		const [low, high] = domain;
		const rough = (high - low) / count;
		const power = 10 ** Math.floor(Math.log10(rough));
		const step = [1, 2, 5, 10].map((factor) => factor * power).find((candidate) => candidate >= rough) ?? rough;
		const values: number[] = [];
		for (let value = Math.ceil(low / step) * step; value <= high + step * 1e-9; value += step) {
			values.push(Number(value.toFixed(6)));
		}
		return values;
	}

	function tickLabel(value: number): string {
		return Number.isInteger(value) ? value.toFixed(0) : value.toFixed(1);
	}

	// one path per run of in-range readings, broken where the laser saw nothing
	const paths = $derived.by(() => {
		const runs: string[] = [];
		let run: string[] = [];
		for (const sample of ordered) {
			if (sample.depth_mm === null) {
				if (run.length > 0) {
					runs.push(run.join(' '));
				}
				run = [];
				continue;
			}
			const command = run.length === 0 ? 'M' : 'L';
			run.push(`${command}${xOf(sample.beam_position_mm).toFixed(1)},${yOf(sample.depth_mm).toFixed(1)}`);
		}
		if (run.length > 0) {
			runs.push(run.join(' '));
		}
		return runs;
	});

	// spans of beam position with nothing in range, from the first such sample to the last
	const gaps = $derived.by(() => {
		const spans: { from: number; to: number }[] = [];
		let start: number | null = null;
		let end = 0;
		for (const sample of ordered) {
			if (sample.depth_mm === null) {
				start ??= sample.beam_position_mm;
				end = sample.beam_position_mm;
			} else if (start !== null) {
				spans.push({ from: start, to: end });
				start = null;
			}
		}
		if (start !== null) {
			spans.push({ from: start, to: end });
		}
		return spans;
	});

	let hovered: CherryPickerLaserSweepSample | null = $state(null);

	function didMovePointer(event: PointerEvent): void {
		const svg = event.currentTarget as SVGSVGElement;
		const box = svg.getBoundingClientRect();
		const x = ((event.clientX - box.left) / box.width) * WIDTH;
		if (ordered.length === 0 || x < MARGIN.left || x > WIDTH - MARGIN.right) {
			hovered = null;
			return;
		}
		hovered = ordered.reduce((best, sample) =>
			Math.abs(xOf(sample.beam_position_mm) - x) < Math.abs(xOf(best.beam_position_mm) - x) ? sample : best
		);
	}

	function depthLabel(depthMm: number | null): string {
		return depthMm === null ? t('Nothing in range') : `${depthMm.toFixed(2)} mm`;
	}

	const tooltip = $derived.by(() => {
		if (hovered === null) {
			return null;
		}
		const x = xOf(hovered.beam_position_mm);
		const lines = [`${hovered.beam_position_mm.toFixed(2)} mm`, depthLabel(hovered.depth_mm)];
		const boxWidth = 140;
		// keep the box inside the plot: flip it left of the crosshair near the right edge
		const left = x + 8 + boxWidth > WIDTH - MARGIN.right ? x - 8 - boxWidth : x + 8;
		return { x, left, boxWidth, lines, y: hovered.depth_mm === null ? null : yOf(hovered.depth_mm) };
	});
</script>

<svg
	viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
	role="img"
	aria-label={t('Laser distance against beam position')}
	onpointermove={didMovePointer}
	onpointerleave={() => (hovered = null)}
>
	{#each gaps as gap, index (index)}
		<rect
			class="gap"
			x={xOf(gap.from)}
			y={MARGIN.top}
			width={Math.max(1, xOf(gap.to) - xOf(gap.from))}
			height={PLOT_H}
		/>
	{/each}

	{#each ticks(yDomain, TICKS_Y) as tick (tick)}
		<line class="grid" x1={MARGIN.left} x2={WIDTH - MARGIN.right} y1={yOf(tick)} y2={yOf(tick)} />
		<text class="tick" x={MARGIN.left - 6} y={yOf(tick)} text-anchor="end" dominant-baseline="middle"
			>{tickLabel(tick)}</text
		>
	{/each}
	{#each ticks(xDomain, TICKS_X) as tick (tick)}
		<text class="tick" x={xOf(tick)} y={HEIGHT - MARGIN.bottom + 16} text-anchor="middle">{tickLabel(tick)}</text>
	{/each}
	<line class="axis" x1={MARGIN.left} x2={WIDTH - MARGIN.right} y1={HEIGHT - MARGIN.bottom} y2={HEIGHT - MARGIN.bottom} />
	<text class="tick" x={MARGIN.left + PLOT_W / 2} y={HEIGHT - 4} text-anchor="middle">{t('Beam position (mm)')}</text>
	<text
		class="tick"
		transform={`translate(12 ${MARGIN.top + PLOT_H / 2}) rotate(-90)`}
		text-anchor="middle">{t('Laser distance (mm)')}</text
	>

	{#each marks as mark, index (index)}
		<line class="mark" x1={xOf(mark)} x2={xOf(mark)} y1={MARGIN.top} y2={HEIGHT - MARGIN.bottom} />
	{/each}

	{#each paths as path, index (index)}
		<path class="line" d={path} />
	{/each}

	{#if tooltip !== null}
		<line class="crosshair" x1={tooltip.x} x2={tooltip.x} y1={MARGIN.top} y2={HEIGHT - MARGIN.bottom} />
		{#if tooltip.y !== null}
			<circle class="marker" cx={tooltip.x} cy={tooltip.y} r="4" />
		{/if}
		<rect class="tooltip" x={tooltip.left} y={MARGIN.top + 4} width={tooltip.boxWidth} height="40" />
		{#each tooltip.lines as line, index (index)}
			<text class="tooltip-text" x={tooltip.left + 8} y={MARGIN.top + 20 + index * 16}>{line}</text>
		{/each}
	{/if}
</svg>
<p class="caption">
	{t('Gray: the laser saw nothing in range there.')}
	{#if marks.length > 0}{t('Dashed: an edge the calibration found.')}{/if}
</p>

<style>
	svg {
		display: block;
		width: 100%;
		max-width: 720px;
		touch-action: none;
	}

	.gap {
		fill: #e6e6e6;
	}

	.grid {
		stroke: #e6e6e6;
		stroke-width: 1;
	}

	.axis {
		stroke: #999;
		stroke-width: 1;
	}

	.tick {
		fill: #555;
		font-size: 11px;
	}

	.line {
		fill: none;
		stroke: black;
		stroke-width: 2;
		stroke-linejoin: round;
	}

	.mark {
		stroke: #1f5fbf;
		stroke-width: 1.5;
		stroke-dasharray: 4 3;
	}

	.crosshair {
		stroke: #999;
		stroke-width: 1;
	}

	.marker {
		fill: black;
		stroke: white;
		stroke-width: 2;
	}

	.tooltip {
		fill: white;
		stroke: black;
	}

	.tooltip-text {
		fill: black;
		font-size: 12px;
	}

	.caption {
		margin: 0.25em 0 0;
		color: #555;
	}
</style>

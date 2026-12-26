<script lang="ts">
	import { onMount } from 'svelte';
	import {
		findCherryPickerShelfEdge,
		findCherryPickerSlotDividers,
		getCherryPickerShelfCalibration,
		saveCherryPickerShelfCalibration,
		type CherryPickerDividerLine,
		type CherryPickerMotor,
		type CherryPickerShelfCalibration,
		type CherryPickerShelfFit
	} from '$lib/api';
	import LaserSweepPlot from '$lib/components/cherry-picker/LaserSweepPlot.svelte';
	import { downloadJson } from '$lib/download';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// The shelf calibration: three Y sweep lines find the shelf's front edge, two X sweep lines
	// find the slot dividers, and Save places the shelf and its slots where they say. Each line
	// is its own request (a sweep, then a home); a failed line stops the rest, so a Stop is
	// never followed by the next sweep.
	let {
		motors,
		busy = false,
		running = $bindable(false),
		onfinish
	}: {
		// for each axis's travel, to fill the sweep ranges
		motors: CherryPickerMotor[];
		// another motion runs on the page or the robot: the buttons wait
		busy?: boolean;
		// true while a line or the save runs
		running?: boolean;
		// reads the motors again once a step ends
		onfinish: () => Promise<void>;
	} = $props();

	// five points on the front edge: its line is the shelf's Y axis, and its angle the shelf's rotation
	const EDGE_LINES = 5;
	const DIVIDER_LINE_Y_MM = [0, 50];
	const DEFAULT_FEED_MM_S = 10;

	let feedMmS: number | null = $state(DEFAULT_FEED_MM_S);

	let calibration = $state<CherryPickerShelfCalibration | null>(null);
	// Y sweeps run from the open side (high Y) down onto the shelf
	let edgeStartMm: number | null = $state(null);
	let edgeEndMm: number | null = $state(null);
	let edgeXMm: (number | null)[] = $state(Array(EDGE_LINES).fill(null));
	// X sweeps run from high X to low: each divider's falling face, where the reading increases, is the one they leave it by
	let dividerStartMm: number | null = $state(null);
	let dividerEndMm: number | null = $state(null);
	let dividerYMm: (number | null)[] = $state([...DIVIDER_LINE_Y_MM]);

	// fill each sweep's range with the axis's full travel, high to low, once it is known
	$effect(() => {
		const x = motors.find((motor) => motor.name === 'cp_x');
		const y = motors.find((motor) => motor.name === 'cp_y');
		if (y !== undefined && edgeStartMm === null && edgeEndMm === null) {
			edgeStartMm = y.maximum;
			edgeEndMm = y.minimum;
		}
		// the edge lines spread evenly over X's travel, ends included
		if (x !== undefined && edgeXMm.every((value) => value === null)) {
			edgeXMm = edgeXMm.map((_, index) => x.minimum + ((x.maximum - x.minimum) * index) / (EDGE_LINES - 1));
		}
		if (x !== undefined && dividerStartMm === null && dividerEndMm === null) {
			dividerStartMm = x.maximum;
			dividerEndMm = x.minimum;
		}
	});

	const fit = $derived(calibration?.fit ?? null);
	const frontEdgeMm = $derived.by(() => {
		const edges = (calibration?.edge_lines ?? [])
			.map((line) => line.edge_y_mm)
			.filter((edge): edge is number => edge !== null);
		return edges.length === 0 ? null : edges.reduce((sum, edge) => sum + edge, 0) / edges.length;
	});

	async function load(): Promise<void> {
		try {
			calibration = await getCherryPickerShelfCalibration();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the shelf calibration.'));
		}
	}

	function isIdle(): boolean {
		return running === false && busy === false;
	}

	function isHighToLow(start: number | null, end: number | null): boolean {
		return start !== null && end !== null && start > end;
	}

	async function runSteps(steps: (() => Promise<CherryPickerShelfCalibration>)[]): Promise<void> {
		running = true;
		try {
			for (const step of steps) {
				calibration = await step();
			}
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The shelf calibration step did not finish.'));
			await load();
		} finally {
			running = false;
			await onfinish();
		}
	}

	async function didClickFindEdge(): Promise<void> {
		if (isIdle() === false) {
			return;
		}
		const start = edgeStartMm;
		const end = edgeEndMm;
		if (isHighToLow(start, end) === false || edgeXMm.some((x) => x === null)) {
			postToast('error', t('Enter a Y range from high to low and an X for every edge line.'));
			return;
		}
		if (feedMmS === null || feedMmS <= 0) {
			postToast('error', t('Enter a feed above zero.'));
			return;
		}
		const feed = feedMmS;
		await runSteps(
			edgeXMm.map(
				(x, line) => () =>
					findCherryPickerShelfEdge({
						line,
						x_mm: x as number,
						start_mm: start as number,
						end_mm: end as number,
						feed_mm_s: feed
					})
			)
		);
	}

	async function didClickFindDividers(): Promise<void> {
		if (isIdle() === false) {
			return;
		}
		const start = dividerStartMm;
		const end = dividerEndMm;
		if (isHighToLow(start, end) === false || dividerYMm.some((y) => y === null)) {
			postToast('error', t('Enter an X range from high to low and a Y for every divider line.'));
			return;
		}
		if (feedMmS === null || feedMmS <= 0) {
			postToast('error', t('Enter a feed above zero.'));
			return;
		}
		const feed = feedMmS;
		await runSteps(
			dividerYMm.map(
				(y, line) => () =>
					findCherryPickerSlotDividers({
						line,
						y_mm: y as number,
						start_mm: start as number,
						end_mm: end as number,
						feed_mm_s: feed
					})
			)
		);
	}

	async function didClickSave(): Promise<void> {
		if (isIdle() === false || fit === null) {
			return;
		}
		await runSteps([saveCherryPickerShelfCalibration]);
	}

	// every line's readings and what it found, the fit and the saved shelf, for tuning the detection
	function didClickDownloadTraces(): void {
		if (calibration === null) {
			return;
		}
		downloadJson('shelf-calibration', calibration);
	}

	function mm(value: number | null | undefined, digits = 2): string {
		return value === null || value === undefined ? '-' : `${value.toFixed(digits)} mm`;
	}

	function degrees(value: number | null): string {
		return value === null ? '-' : `${value.toFixed(3)}°`;
	}

	function faces(line: CherryPickerDividerLine): string {
		return line.dividers.map((divider) => (divider.falling_mm === null ? '?' : divider.falling_mm.toFixed(2))).join(', ');
	}

	function widths(line: CherryPickerDividerLine): string {
		return line.dividers.map((divider) => (divider.width_mm === null ? '?' : divider.width_mm.toFixed(1))).join(', ');
	}

	function dividerMarks(line: CherryPickerDividerLine): number[] {
		return line.dividers
			.flatMap((divider) => [divider.falling_mm, divider.rising_mm])
			.filter((face): face is number => face !== null);
	}

	function largestResidual(shelfFit: CherryPickerShelfFit): number {
		return Math.max(...shelfFit.residuals_mm.map((residual) => Math.abs(residual)));
	}

	onMount(() => {
		void load();
	});
</script>

<h3>{t('Shelf calibration')}</h3>
<p class="hint">
	{t('Each line is a laser sweep: Z rises first and the gantry homes after it.')}
	{t('Run the edge lines over slot centres, clear of the dividers, and keep labware off the shelf.')}
</p>

<label class="feed">
	{t('Feed (mm/s)')}
	<input type="number" step="any" min="0" bind:value={feedMmS} />
</label>

<div class="scroll-x">
	<table class="inputs">
		<thead>
			<tr>
				<th>{t('Calibration step')}</th>
				<th>{t('From (mm)')}</th>
				<th>{t('To (mm)')}</th>
				<th>{t('Lines at (mm)')}</th>
				<th></th>
			</tr>
		</thead>
		<tbody>
			<tr>
				<td>{t('Shelf edge: Y sweeps')}</td>
				<td><input type="number" step="any" bind:value={edgeStartMm} aria-label={t('Edge sweep from Y (mm)')} /></td>
				<td><input type="number" step="any" bind:value={edgeEndMm} aria-label={t('Edge sweep to Y (mm)')} /></td>
				<td class="lines">
					{#each edgeXMm as _, index (index)}
						<input
							type="number"
							step="any"
							bind:value={edgeXMm[index]}
							placeholder="X"
							aria-label={t('Edge line X (mm)')}
						/>
					{/each}
				</td>
				<td>
					<button type="button" onclick={didClickFindEdge} disabled={isIdle() === false}>{t('Find Shelf Edge')}</button>
				</td>
			</tr>
			<tr>
				<td>{t('Slot dividers: X sweeps')}</td>
				<td><input type="number" step="any" bind:value={dividerStartMm} aria-label={t('Divider sweep from X (mm)')} /></td>
				<td><input type="number" step="any" bind:value={dividerEndMm} aria-label={t('Divider sweep to X (mm)')} /></td>
				<td class="lines">
					{#each dividerYMm as _, index (index)}
						<input
							type="number"
							step="any"
							bind:value={dividerYMm[index]}
							placeholder="Y"
							aria-label={t('Divider line Y (mm)')}
						/>
					{/each}
				</td>
				<td>
					<button type="button" onclick={didClickFindDividers} disabled={isIdle() === false}
						>{t('Find Slot Dividers')}</button
					>
				</td>
			</tr>
		</tbody>
	</table>
</div>

{#if calibration !== null && (calibration.edge_lines.length > 0 || calibration.divider_lines.length > 0)}
	<div class="scroll-x results">
		<table>
			<thead>
				<tr>
					<th>{t('Sweep line')}</th>
					<th>{t('At (mm)')}</th>
					<th>{t('Line result')}</th>
					<th>{t('Detail')}</th>
				</tr>
			</thead>
			<tbody>
				{#each calibration.edge_lines as line (line.line)}
					<tr>
						<td>{t('Edge')} {line.line + 1}</td>
						<td>X {line.x_mm.toFixed(1)}</td>
						<td class:warn={line.edge_y_mm === null}>
							{line.edge_y_mm === null ? t('No edge found') : `Y ${line.edge_y_mm.toFixed(2)} mm`}
						</td>
						<td>{t('Shelf reading')} {mm(line.surface_mm)}</td>
					</tr>
				{/each}
				{#each calibration.divider_lines as line (line.line)}
					<tr>
						<td>{t('Dividers')} {line.line + 1}</td>
						<td class:warn={frontEdgeMm !== null && line.y_mm >= frontEdgeMm}>
							Y {line.y_mm.toFixed(1)}
							{#if frontEdgeMm !== null && line.y_mm >= frontEdgeMm}({t('off the shelf')}){/if}
						</td>
						<td class:warn={line.dividers.length < 2}>{line.dividers.length} {t('Dividers')}</td>
						<td>
							{t('Falling faces X')}: {faces(line)}<br />
							{t('Widths')}: {widths(line)}
						</td>
					</tr>
				{/each}
			</tbody>
		</table>
	</div>
{/if}

{#if fit !== null}
	{@const tolerance = fit.agreement_tolerance_mm}
	<div class="scroll-x results">
		<table>
			<tbody>
				<tr>
					<td>{t('Shelf origin (X, Y), mm')}</td>
					<td>{fit.x_mm.toFixed(2)}, {fit.y_mm.toFixed(2)}</td>
				</tr>
				<tr>
					<td>{t('Slots')}</td>
					<td>{fit.num_slots}</td>
				</tr>
				<tr>
					<td>{t('Pitch')}</td>
					<td class:warn={Math.abs(fit.pitch_mm - fit.expected_pitch_mm) > tolerance}>
						{mm(fit.pitch_mm)} ({t('Expected')} {mm(fit.expected_pitch_mm, 0)})
					</td>
				</tr>
				<tr>
					<td>{t('Largest divider off the pitch')}</td>
					<td class:warn={largestResidual(fit) > tolerance}>{mm(largestResidual(fit))}</td>
				</tr>
				<tr>
					<td>{t('Shelf rotation')}</td>
					<td>{degrees(fit.rotation_deg)}</td>
				</tr>
				<tr>
					<td>{t('Rotation matrix')}</td>
					<td>{fit.rotation.map((row) => `[${row.map((value) => value.toFixed(6)).join(', ')}]`).join(' ')}</td>
				</tr>
				<tr>
					<td>{t('Farthest edge point off the fitted edge')}</td>
					<td class:warn={fit.edge_residual_mm > tolerance}>{mm(fit.edge_residual_mm)}</td>
				</tr>
				<tr>
					<td>{t('Divider lines disagree by')}</td>
					<td class:warn={fit.line_spread_mm > tolerance}>{mm(fit.line_spread_mm)}</td>
				</tr>
				<tr>
					<td>{t('First divider off square to the edge')}</td>
					<td>{degrees(fit.divider_skew_deg)}</td>
				</tr>
				<tr>
					<td>{t('Divider widths')}</td>
					<td class:warn={fit.widths_ok === false}>{fit.widths_ok ? t('As expected') : t('Check: not 9 mm')}</td>
				</tr>
				<tr>
					<td>{t('Floor reading (shelf Z)')}</td>
					<td>{mm(fit.floor_mm)}</td>
				</tr>
			</tbody>
		</table>
	</div>
	<p class="hint">{t('Red values are past the tolerance: check the traces below before saving.')}</p>
{/if}

<div class="buttons">
	<button type="button" onclick={didClickSave} disabled={isIdle() === false || fit === null}>{t('Save Calibration')}</button>
	<button
		type="button"
		onclick={didClickDownloadTraces}
		disabled={calibration === null || (calibration.edge_lines.length === 0 && calibration.divider_lines.length === 0)}
		>{t('Download Calibration Traces')}</button
	>
</div>

{#if calibration?.shelf}
	<div class="scroll-x results">
		<table>
			<tbody>
				<tr>
					<td>{t('Saved shelf origin (X, Y), mm')}</td>
					<td>{calibration.shelf.x_mm.toFixed(2)}, {calibration.shelf.y_mm.toFixed(2)}</td>
				</tr>
				<tr>
					<td>{t('Saved shelf rotation')}</td>
					<td>{degrees(calibration.shelf.rotation_deg)}</td>
				</tr>
				<tr>
					<td>{t('Saved slots (shelf Y mm)')}</td>
					<td>
						{calibration.shelf.slots.map((slot) => `${slot.id}: ${slot.y_mm.toFixed(2)}`).join(', ')}
					</td>
				</tr>
			</tbody>
		</table>
	</div>
{/if}

{#if calibration !== null}
	{#each calibration.edge_lines as line (line.line)}
		<details>
			<summary>{t('Edge')} {line.line + 1} (X {line.x_mm.toFixed(1)})</summary>
			<LaserSweepPlot samples={line.samples} marks={line.edge_y_mm === null ? [] : [line.edge_y_mm]} />
		</details>
	{/each}
	{#each calibration.divider_lines as line (line.line)}
		<details>
			<summary>{t('Dividers')} {line.line + 1} (Y {line.y_mm.toFixed(1)})</summary>
			<LaserSweepPlot samples={line.samples} marks={dividerMarks(line)} />
		</details>
	{/each}
{/if}

<style>
	h3 {
		margin: 1.5em 0 0.25em;
	}

	.hint {
		margin-top: 0;
	}

	.feed {
		display: inline-flex;
		gap: 0.5em;
		align-items: center;
		margin-bottom: 0.5em;
	}

	.feed input {
		width: 5em;
	}

	.inputs input {
		width: 6em;
	}

	.lines {
		display: flex;
		gap: 0.25em;
	}

	.results {
		margin-top: 1em;
	}

	.buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
		margin: 1em 0;
	}

	.warn {
		color: #c00000;
		text-decoration: underline;
	}

	details {
		margin-top: 0.5em;
	}
</style>

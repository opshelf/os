<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getCherryPickerMotors,
		recordCherryPickerLaserSweep,
		type CherryPickerLaserSweep,
		type CherryPickerLaserSweepRequest,
		type CherryPickerMotor
	} from '$lib/api';
	import LaserReadout from '$lib/components/cherry-picker/LaserReadout.svelte';
	import LaserSweepPlot from '$lib/components/cherry-picker/LaserSweepPlot.svelte';
	import ShelfAssignmentSection from '$lib/components/cherry-picker/ShelfAssignmentSection.svelte';
	import ShelfFitSection from '$lib/components/cherry-picker/ShelfFitSection.svelte';
	import ShelfLaserCalibrationSection from '$lib/components/cherry-picker/ShelfLaserCalibrationSection.svelte';
	import { downloadJson } from '$lib/download';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	// Shelf calibration for the cherry picker: find the shelf's front edge and slot dividers
	// with the laser and save the shelf there (ShelfFitSection), or record one laser sweep along
	// X or Y to look at its readings.
	const POLL_INTERVAL_MS = 2000;
	const DEFAULT_FEED_MM_S = 10;

	type SweepAxis = CherryPickerLaserSweepRequest['axis'];

	let motors: CherryPickerMotor[] = $state([]);
	let isEnabled = $state(true);
	let isBusy = $state(false);
	let isSweeping = $state(false);
	// a shelf calibration line or save is running
	let isCalibrating = $state(false);
	const pollState = createToastSource('error');

	let axis: SweepAxis = $state('cp_x');
	let startMm: number | null = $state(null);
	let endMm: number | null = $state(null);
	let fixedMm: number | null = $state(null);
	let feedMmS: number | null = $state(DEFAULT_FEED_MM_S);
	let sweep = $state<CherryPickerLaserSweep | null>(null);
	// bumped to re-read the shelf assignment after the shelf's laser calibration
	let assignmentVersion = $state(0);

	const sweptMotor = $derived(motors.find((motor) => motor.name === axis));
	const heldMotor = $derived(motors.find((motor) => motor.name === (axis === 'cp_x' ? 'cp_y' : 'cp_x')));
	const outOfRangeCount = $derived(sweep?.samples.filter((sample) => sample.depth_mm === null).length ?? 0);

	async function refresh(): Promise<void> {
		try {
			const result = await getCherryPickerMotors();
			isEnabled = result.enabled;
			isBusy = result.busy;
			// a busy read carries no motors; keep the last positions on screen until it stops
			if (result.busy === false) {
				motors = result.motors;
			}
			pollState.report('');
		} catch (err) {
			pollState.report(err instanceof Error ? err.message : t('Failed to read the cherry picker motors.'));
		}
	}

	function isIdle(): boolean {
		return isSweeping === false && isCalibrating === false && isBusy === false;
	}

	function rangeLabel(motor: CherryPickerMotor | undefined): string {
		return motor === undefined ? '' : `${motor.minimum}-${motor.maximum}`;
	}

	async function didClickRecordSweep(): Promise<void> {
		if (isIdle() === false) {
			return;
		}
		if (startMm === null || endMm === null || fixedMm === null) {
			postToast('error', t('Enter a start, an end and a held position.'));
			return;
		}
		if (feedMmS === null || feedMmS <= 0) {
			postToast('error', t('Enter a feed above zero.'));
			return;
		}
		isSweeping = true;
		try {
			sweep = await recordCherryPickerLaserSweep({
				axis,
				start_mm: startMm,
				end_mm: endMm,
				fixed_mm: fixedMm,
				feed_mm_s: feedMmS
			});
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The laser sweep did not finish.'));
		} finally {
			isSweeping = false;
			await refresh();
		}
	}

	function didClickDownload(): void {
		if (sweep === null) {
			return;
		}
		downloadJson(`laser-sweep-${sweep.axis}`, sweep);
	}

	onMount(() => {
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;

		async function poll(): Promise<void> {
			// a sweep or calibration step refreshes when it ends, and reads during it would only answer busy
			if (isSweeping === false && isCalibrating === false) {
				await refresh();
			}
			if (isActive === true) {
				timer = setTimeout(poll, POLL_INTERVAL_MS);
			}
		}

		void poll();
		return () => {
			isActive = false;
			if (timer !== null) {
				clearTimeout(timer);
			}
			pollState.report('');
		};
	});
</script>

{#if isEnabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{/if}

<LaserReadout paused={isSweeping === true || isCalibrating === true} />

<ShelfFitSection
	{motors}
	busy={isSweeping === true || isBusy === true}
	bind:running={isCalibrating}
	onfinish={refresh}
/>

<h3>{t('Laser sweep')}</h3>
<p class="hint">{t('The sweep raises Z first and homes the gantry when it finishes.')}</p>

<div class="scroll-x">
	<table class="sweep">
		<thead>
			<tr>
				<th>{t('Sweep axis')}</th>
				<th>{t('Start (mm)')}</th>
				<th>{t('End (mm)')}</th>
				<th>{t('Other axis held at (mm)')}</th>
				<th>{t('Feed (mm/s)')}</th>
			</tr>
		</thead>
		<tbody>
			<tr>
				<td>
					<select bind:value={axis} aria-label={t('Sweep axis')}>
						<option value="cp_x">X</option>
						<option value="cp_y">Y</option>
					</select>
				</td>
				<td>
					<input type="number" step="any" bind:value={startMm} placeholder={rangeLabel(sweptMotor)} aria-label={t('Start (mm)')} />
				</td>
				<td>
					<input type="number" step="any" bind:value={endMm} placeholder={rangeLabel(sweptMotor)} aria-label={t('End (mm)')} />
				</td>
				<td>
					<input
						type="number"
						step="any"
						bind:value={fixedMm}
						placeholder={rangeLabel(heldMotor)}
						aria-label={t('Other axis held at (mm)')}
					/>
				</td>
				<td>
					<input type="number" step="any" min="0" bind:value={feedMmS} aria-label={t('Feed (mm/s)')} />
				</td>
			</tr>
		</tbody>
	</table>
</div>

<div class="buttons">
	<button type="button" onclick={didClickRecordSweep} disabled={isIdle() === false}>{t('Record Sweep')}</button>
	<button type="button" onclick={didClickDownload} disabled={sweep === null}>{t('Download Sweep JSON')}</button>
</div>

{#if sweep !== null}
	<div class="scroll-x summary">
		<table>
			<tbody>
				<tr>
					<td>{t('Readings')}</td>
					<td>{sweep.samples.length}</td>
				</tr>
				<tr>
					<td>{t('Nothing in range')}</td>
					<td>{outOfRangeCount}</td>
				</tr>
				<tr>
					<td>{t('Dropped reads')}</td>
					<td>{sweep.dropped_slow_reads}</td>
				</tr>
				<tr>
					<td>{t('Failed reads')}</td>
					<td>{sweep.failed_reads}</td>
				</tr>
				<tr>
					<td>{t('Flight time')}</td>
					<td>{sweep.duration_s.toFixed(1)} s</td>
				</tr>
				<tr>
					<td>{t('Read lag correction')}</td>
					<td>{(sweep.capture_latency_s * 1000).toFixed(0)} ms</td>
				</tr>
			</tbody>
		</table>
	</div>

	<LaserSweepPlot samples={sweep.samples} />

	<details>
		<summary>{t('Every reading')}</summary>
		<div class="scroll-x">
			<table>
				<thead>
					<tr>
						<th>{t('Beam position (mm)')}</th>
						<th>{t('Encoder position (mm)')}</th>
						<th>{t('Laser distance (mm)')}</th>
						<th>{t('Time (s)')}</th>
					</tr>
				</thead>
				<tbody>
					{#each sweep.samples as sample, index (index)}
						<tr>
							<td>{sample.beam_position_mm.toFixed(2)}</td>
							<td>{sample.position_mm.toFixed(2)}</td>
							<td>{sample.depth_mm === null ? '-' : sample.depth_mm.toFixed(2)}</td>
							<td>{sample.elapsed_s.toFixed(3)}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	</details>
{/if}

{#key assignmentVersion}
	<ShelfAssignmentSection />
{/key}

<!-- a shelf calibration can add or move the shelf's cells: re-read the assignment -->
<ShelfLaserCalibrationSection oncompleted={() => (assignmentVersion += 1)} />

<style>
	h3 {
		margin: 1.5em 0 0.25em;
	}

	.buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
		margin: 1em 0;
	}

	.hint {
		margin-top: 0;
	}

	.sweep input {
		width: 7em;
	}

	.summary {
		margin-bottom: 1em;
	}

	details {
		margin-top: 1em;
	}
</style>

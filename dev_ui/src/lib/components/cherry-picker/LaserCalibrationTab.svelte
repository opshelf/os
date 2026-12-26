<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getCherryPickerLaserCalibration,
		getCherryPickerMotors,
		runCherryPickerLaserCalibrationStep,
		setCherryPickerLaserOffset,
		type CherryPickerLaserCalibration,
		type CherryPickerLaserCalibrationStep,
		type CherryPickerMotor
	} from '$lib/api';
	import MotorTable from '$lib/components/cherry-picker/MotorTable.svelte';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	const POLL_INTERVAL_MS = 2000;

	let motors: CherryPickerMotor[] = $state([]);
	// the motors table's rows: every motor but the revolute, which the calibration does not use
	const calibrationMotors = $derived(motors.filter((motor) => motor.name !== 'cp_revolute'));
	let calibration: CherryPickerLaserCalibration | null = $state(null);
	let isBusy = $state(false);
	// a move, jog or home from the motor table is running
	let isTableMoving = $state(false);
	let runningStep: CherryPickerLaserCalibrationStep | null = $state(null);
	// the hand-entered offset, X, Y, Z in mm; filled from the saved offset once it is read
	let offsetMm: (number | null)[] = $state([null, null, null]);
	let isSavingOffset = $state(false);
	// The poll repeats, so a failing read is one condition, not a toast per tick.
	const pollState = createToastSource('error');

	async function refresh(): Promise<void> {
		try {
			const [motorResult, calibrationResult] = await Promise.all([
				getCherryPickerMotors(),
				getCherryPickerLaserCalibration()
			]);
			isBusy = motorResult.busy;
			// a busy read carries no motors; keep the last positions on screen until it stops
			if (motorResult.busy === false) {
				motors = motorResult.motors;
			}
			calibration = calibrationResult;
			if (offsetMm.every((value) => value === null) && calibrationResult.laser_position !== null) {
				offsetMm = [...calibrationResult.laser_position];
			}
			pollState.report('');
		} catch (err) {
			pollState.report(err instanceof Error ? err.message : t('Failed to read the cherry picker motors.'));
		}
	}

	function pointLabel(point: [number, number, number] | null | undefined): string {
		if (point === null || point === undefined) {
			return '-';
		}
		return point.map((value) => value.toFixed(2)).join(', ');
	}

	function readingLabel(reading: number | null | undefined): string {
		return reading === null || reading === undefined ? '-' : `${reading.toFixed(2)} mm`;
	}

	function isIdle(): boolean {
		return isTableMoving === false && runningStep === null && isSavingOffset === false && isBusy === false;
	}

	async function didClickStep(step: CherryPickerLaserCalibrationStep): Promise<void> {
		if (isIdle() === false) {
			return;
		}
		runningStep = step;
		try {
			calibration = await runCherryPickerLaserCalibrationStep(step);
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The laser calibration step did not finish.'));
		} finally {
			runningStep = null;
			await refresh();
		}
	}

	async function didClickSaveOffset(): Promise<void> {
		if (isIdle() === false) {
			return;
		}
		const [x, y, z] = offsetMm;
		if (typeof x !== 'number' || typeof y !== 'number' || typeof z !== 'number') {
			postToast('error', t('Enter X, Y and Z.'));
			return;
		}
		isSavingOffset = true;
		try {
			calibration = await setCherryPickerLaserOffset({ x_mm: x, y_mm: y, z_mm: z });
			offsetMm = calibration.laser_position !== null ? [...calibration.laser_position] : offsetMm;
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The laser offset was not saved.'));
		} finally {
			isSavingOffset = false;
			await refresh();
		}
	}

	onMount(() => {
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;

		async function poll(): Promise<void> {
			// a move or step refreshes when it ends, and reads during it would only answer busy
			if (isTableMoving === false && runningStep === null) {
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

{#if calibration?.enabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{/if}

<p class="hint">
	{t('Select a motor, then press A or D to jog it by its increment.')}
	{t('Safe Z is off on this tab: X and Y move without raising Z first.')}
</p>

<MotorTable
	motors={calibrationMotors}
	busy={runningStep !== null || isBusy === true}
	zGuard={false}
	bind:moving={isTableMoving}
	onrefresh={refresh}
/>

<div class="buttons">
	<button type="button" onclick={() => didClickStep('gantry')} disabled={isIdle() === false}>
		{t('Set Gripper Position')}
	</button>
	<button type="button" onclick={() => didClickStep('laser-manual')} disabled={isIdle() === false}>
		{t('Set Laser Position - Manual')}
	</button>
	<button type="button" onclick={() => didClickStep('save')} disabled={isIdle() === false}>
		{t('Save Calibration')}
	</button>
</div>

<div class="scroll-x recorded">
	<table>
		<tbody>
			<tr>
				<td>{t('Gripper position (X, Y, Z) mm')}</td>
				<td>{pointLabel(calibration?.gantry)}</td>
			</tr>
			<tr>
				<td>{t('Laser position (X, Y, Z) mm')}</td>
				<td>{pointLabel(calibration?.laser)}</td>
			</tr>
			<tr>
				<td>{t('Laser reading')}</td>
				<td>{readingLabel(calibration?.laser_reading_mm)}</td>
			</tr>
			<tr>
				<td>{t('Saved laser offset (X, Y, Z) mm')}</td>
				<td>{pointLabel(calibration?.laser_position)}</td>
			</tr>
		</tbody>
	</table>
</div>

<!-- typing here must not jog the selected motor -->
<div class="manual-offset" data-no-jog>
	<h3>{t('Manual offset')}</h3>
	<p class="hint">
		{t('Enter the laser offset in the gripper frame and save it in place of a measured calibration.')}
	</p>
	<div class="buttons">
		{#each ['X', 'Y', 'Z'] as axis, index (axis)}
			<label>
				{axis}
				<input type="number" step="0.01" placeholder="mm" bind:value={offsetMm[index]} disabled={isIdle() === false} />
			</label>
		{/each}
		<button type="button" onclick={() => didClickSaveOffset()} disabled={isIdle() === false}>
			{t('Save Offset')}
		</button>
	</div>
</div>

<style>
	.buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
		margin-top: 1em;
	}

	.hint {
		margin-top: 0;
	}

	.recorded {
		margin-top: 1em;
	}

	.manual-offset {
		margin-top: 1.5em;
	}

	.manual-offset h3 {
		margin-bottom: 0.25em;
	}

	.manual-offset input {
		width: 7em;
	}
</style>

<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getCherryPickerMotors,
		homeCherryPicker,
		runCherryPickerCommand,
		type CherryPickerCommand,
		type CherryPickerMotor
	} from '$lib/api';
	import MotorTable from '$lib/components/cherry-picker/MotorTable.svelte';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	const POLL_INTERVAL_MS = 2000;

	let motors: CherryPickerMotor[] = $state([]);
	let isEnabled: boolean | null = $state(null);
	let isBusy = $state(false);
	let isLoading = $state(true);
	// a move, jog or home from the motor table is running
	let isTableMoving = $state(false);
	let isHoming = $state(false);
	let runningCommand: CherryPickerCommand | null = $state(null);

	// the Advanced table: multi-axis commands, each taking a gantry X, Y and Z in mm; an empty
	// field keeps that axis where it is
	const COMMANDS: { command: CherryPickerCommand; label: string }[] = [
		{ command: 'safe-move', label: 'Safe Move' },
		{ command: 'pick', label: 'Pick' },
		{ command: 'place', label: 'Place' }
	];
	let commandInputs: Record<CherryPickerCommand, { x: number | null; y: number | null; z: number | null }> =
		$state({
			'safe-move': { x: null, y: null, z: null },
			pick: { x: null, y: null, z: null },
			place: { x: null, y: null, z: null }
		});
	// The poll repeats, so a failing read is one condition, not a toast per tick.
	const pollState = createToastSource('error');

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
		} finally {
			isLoading = false;
		}
	}

	function parsedNumber(value: number | null | undefined): number | null {
		return typeof value === 'number' && Number.isFinite(value) ? value : null;
	}

	// Z up, then Y and X, then the tube gripper: one sequence, so no motor homes on its own
	async function didClickHome(): Promise<void> {
		if (isMotionIdle() === false) {
			return;
		}
		isHoming = true;
		try {
			await homeCherryPicker();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker did not finish homing.'));
		} finally {
			isHoming = false;
			await refresh();
		}
	}

	async function didClickExecute(command: CherryPickerCommand): Promise<void> {
		if (isMotionIdle() === false) {
			return;
		}
		// an empty field leaves that axis where it is
		const input = commandInputs[command];
		runningCommand = command;
		try {
			await runCherryPickerCommand(command, {
				x_mm: parsedNumber(input.x),
				y_mm: parsedNumber(input.y),
				z_mm: parsedNumber(input.z)
			});
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker did not finish the command.'));
		} finally {
			runningCommand = null;
			await refresh();
		}
	}

	function isMotionIdle(): boolean {
		return isTableMoving === false && isHoming === false && runningCommand === null && isBusy === false;
	}

	onMount(() => {
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;

		async function poll(): Promise<void> {
			// a move or home refreshes when it ends, and reads during it would only answer busy
			if (isTableMoving === false && isHoming === false) {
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

{#if isLoading === true}
	<p>{t('Loading motors...')}</p>
{:else if isEnabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{:else if isEnabled === true}
	<p class="hint">
		{#if isBusy === true}
			{t('The cherry picker is moving. Positions update when it stops.')}
		{:else}
			{t('Select a motor, then press A or D to jog it by its increment.')}
		{/if}
		{t('Safe Z is off in the motor table: X and Y move without raising Z first.')}
	</p>

	<div class="actions">
		<button type="button" onclick={() => void didClickHome()} disabled={isMotionIdle() === false}>
			{t('Home all')}
		</button>
	</div>

	<MotorTable
		{motors}
		busy={isHoming === true || runningCommand !== null || isBusy === true}
		zGuard={false}
		bind:moving={isTableMoving}
		onrefresh={refresh}
	/>

	<div class="scroll-x advanced" data-no-jog>
		<table>
			<thead>
				<tr>
					<th colspan="5">{t('Advanced')}</th>
				</tr>
				<tr>
					<th>{t('Command')}</th>
					<th>X</th>
					<th>Y</th>
					<th>Z</th>
					<th></th>
				</tr>
			</thead>
			<tbody>
				{#each COMMANDS as row (row.command)}
					<tr>
						<td>{t(row.label)}</td>
						<td>
							<input type="number" step="0.1" placeholder={t('Current')} bind:value={commandInputs[row.command].x} />
						</td>
						<td>
							<input type="number" step="0.1" placeholder={t('Current')} bind:value={commandInputs[row.command].y} />
						</td>
						<td>
							<input type="number" step="0.1" placeholder={t('Current')} bind:value={commandInputs[row.command].z} />
						</td>
						<td>
							<button
								type="button"
								onclick={() => didClickExecute(row.command)}
								disabled={isMotionIdle() === false}
							>
								{t('Execute')}
							</button>
						</td>
					</tr>
				{/each}
			</tbody>
		</table>
	</div>
{:else}
	<p>{t('Failed to read the cherry picker motors.')}</p>
{/if}

<style>
	td {
		white-space: nowrap;
	}

	.hint {
		margin-top: 0;
	}

	.actions {
		margin-bottom: 8px;
	}

	.advanced {
		margin-top: 1.5em;
	}

	button {
		margin-top: 0;
	}

	input[type='number'] {
		width: 80px;
		margin-right: 4px;
	}
</style>

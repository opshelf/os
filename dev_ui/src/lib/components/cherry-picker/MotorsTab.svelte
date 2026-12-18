<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getCherryPickerMotors,
		homeCherryPicker,
		homeCherryPickerMotor,
		jogCherryPickerMotor,
		moveCherryPickerMotor,
		type CherryPickerMotor,
		type CherryPickerMotorName,
		type CherryPickerMotorUnit
	} from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	const POLL_INTERVAL_MS = 2000;

	// a first increment that moves each kind of motor a visible but small amount
	const DEFAULT_INCREMENT: Record<CherryPickerMotorUnit, number> = {
		mm: 1,
		percent: 5,
		degrees: 5
	};

	const UNIT_LABEL: Record<CherryPickerMotorUnit, string> = {
		mm: 'mm',
		percent: '%',
		degrees: 'deg'
	};

	let motors: CherryPickerMotor[] = $state([]);
	let isEnabled: boolean | null = $state(null);
	let isBusy = $state(false);
	let isLoading = $state(true);
	let selectedMotor: CherryPickerMotorName | null = $state(null);
	let movingMotor: CherryPickerMotorName | null = $state(null);
	let isHoming = $state(false);
	// number inputs bind a number, or null while the field is empty
	let targets: Record<string, number | null> = $state({});
	let increments: Record<string, number | null> = $state({});
	// The poll repeats, so a failing read is one condition, not a toast per tick.
	const pollState = createToastSource('error');

	function motorLabel(name: CherryPickerMotorName): string {
		switch (name) {
			case 'cp_x':
				return 'X';
			case 'cp_y':
				return 'Y';
			case 'cp_z':
				return 'Z';
			case 'cp_tube_gripper':
				return t('tube gripper');
			case 'cp_revolute':
				return t('revolute');
		}
	}

	function positionLabel(motor: CherryPickerMotor): string {
		if (motor.position === null) {
			return '-';
		}
		const digits = motor.unit === 'mm' ? 2 : 1;
		return `${motor.position.toFixed(digits)} ${UNIT_LABEL[motor.unit]}`;
	}

	function homedLabel(motor: CherryPickerMotor): string {
		if (motor.homed === null) {
			return '-';
		}
		return motor.homed === true ? t('yes') : t('no');
	}

	function rangeLabel(motor: CherryPickerMotor): string {
		return `${motor.minimum} – ${motor.maximum} ${UNIT_LABEL[motor.unit]}`;
	}

	async function refresh(): Promise<void> {
		try {
			const result = await getCherryPickerMotors();
			isEnabled = result.enabled;
			isBusy = result.busy;
			// a busy read carries no motors; keep the last positions on screen until it stops
			if (result.busy === false) {
				motors = result.motors;
				// seed once: a field the user cleared reads null and must stay empty
				for (const motor of result.motors) {
					if (!(motor.name in increments)) {
						increments[motor.name] = DEFAULT_INCREMENT[motor.unit];
					}
				}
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

	async function runMotion(name: CherryPickerMotorName, motion: () => Promise<unknown>): Promise<void> {
		if (movingMotor !== null || isHoming === true) {
			return;
		}
		movingMotor = name;
		try {
			await motion();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker motor did not move.'));
		} finally {
			movingMotor = null;
			await refresh();
		}
	}

	function didClickMove(name: CherryPickerMotorName): void {
		const position = parsedNumber(targets[name]);
		if (position === null) {
			postToast('error', t('Enter a target position.'));
			return;
		}
		void runMotion(name, () => moveCherryPickerMotor(name, position));
	}

	function jog(name: CherryPickerMotorName, direction: -1 | 1): void {
		const increment = parsedNumber(increments[name]);
		if (increment === null || increment <= 0) {
			postToast('error', t('Enter an increment above zero.'));
			return;
		}
		void runMotion(name, () => jogCherryPickerMotor(name, direction * increment));
	}

	// Z up, then Y and X, then the tube gripper: one sequence, so no motor homes on its own
	async function didClickHome(): Promise<void> {
		if (movingMotor !== null || isHoming === true) {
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

	function isMotionIdle(): boolean {
		return movingMotor === null && isHoming === false && isBusy === false;
	}

	function isMotorUsable(motor: CherryPickerMotor): boolean {
		return motor.connected === true && isMotionIdle();
	}

	// typing text must not jog; a number field takes no letters, so A and D jog from it
	function isTypingTarget(target: EventTarget | null): boolean {
		if (target instanceof HTMLInputElement) {
			return !['radio', 'checkbox', 'button', 'number'].includes(target.type);
		}
		if (target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement) {
			return true;
		}
		return target instanceof HTMLElement && target.isContentEditable === true;
	}

	function didPressKey(event: KeyboardEvent): void {
		if (event.repeat === true || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) {
			return;
		}
		const key = event.key.toLowerCase();
		if (key !== 'a' && key !== 'd') {
			return;
		}
		if (isTypingTarget(event.target) === true) {
			return;
		}
		const motor = motors.find((candidate) => candidate.name === selectedMotor);
		if (motor === undefined || isMotorUsable(motor) === false) {
			return;
		}
		event.preventDefault();
		jog(motor.name, key === 'a' ? -1 : 1);
	}

	onMount(() => {
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;

		async function poll(): Promise<void> {
			// a move or home refreshes when it ends, and reads during it would only answer busy
			if (movingMotor === null && isHoming === false) {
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

<svelte:window onkeydown={didPressKey} />

{#if isLoading === true}
	<p>{t('loading motors...')}</p>
{:else if isEnabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{:else if isEnabled === true}
	<p class="hint">
		{#if isBusy === true}
			{t('The cherry picker is moving. Positions update when it stops.')}
		{:else}
			{t('Select a motor, then press A or D to jog it by its increment.')}
		{/if}
	</p>

	<div class="actions">
		<button type="button" onclick={() => void didClickHome()} disabled={isMotionIdle() === false}>
			{t('home all')}
		</button>
	</div>

	<div class="scroll-x">
		<table>
			<thead>
				<tr>
					<th>{t('jog')}</th>
					<th>{t('motor')}</th>
					<th>{t('connected')}</th>
					<th>{t('POSITION')}</th>
					<th>{t('homed')}</th>
					<th>{t('home')}</th>
					<th>{t('range')}</th>
					<th>{t('move to')}</th>
					<th>{t('increment')}</th>
				</tr>
			</thead>
			<tbody>
				{#each motors as motor (motor.name)}
					<!-- any control in a row selects it, so A and D jog the motor being edited -->
					<tr
						class:selected={selectedMotor === motor.name}
						onfocusin={() => (selectedMotor = motor.name)}
					>
						<td class="center">
							<input
								type="radio"
								name="cherry-picker-jog"
								aria-label={motorLabel(motor.name)}
								checked={selectedMotor === motor.name}
								onchange={() => (selectedMotor = motor.name)}
							/>
						</td>
						<td>{motorLabel(motor.name)}</td>
						<td>
							{#if motor.connected === true}
								<span class="status-ok">{t('yes')}</span>
							{:else}
								<span class="status-error">{t('no')}</span>
							{/if}
						</td>
						<td class="number">{positionLabel(motor)}</td>
						<td>{homedLabel(motor)}</td>
						<td>
							<!-- the revolute has no home; null homed marks it -->
							{#if motor.homed === null}
								-
							{:else}
								<button
									type="button"
									onclick={() => void runMotion(motor.name, () => homeCherryPickerMotor(motor.name))}
									disabled={isMotorUsable(motor) === false}
								>
									{t('home')}
								</button>
							{/if}
						</td>
						<td class="number">{rangeLabel(motor)}</td>
						<td>
							<input
								type="number"
								step="0.1"
								min={motor.minimum}
								max={motor.maximum}
								placeholder={UNIT_LABEL[motor.unit]}
								bind:value={targets[motor.name]}
								disabled={isMotorUsable(motor) === false}
							/>
							<button
								type="button"
								onclick={() => didClickMove(motor.name)}
								disabled={isMotorUsable(motor) === false}
							>
								{t('go')}
							</button>
						</td>
						<td>
							<input
								type="number"
								step="0.1"
								min="0"
								placeholder={UNIT_LABEL[motor.unit]}
								bind:value={increments[motor.name]}
							/>
							<button
								type="button"
								title="A"
								aria-label={t('jog back')}
								onclick={() => jog(motor.name, -1)}
								disabled={isMotorUsable(motor) === false}
							>
								−
							</button>
							<button
								type="button"
								title="D"
								aria-label={t('jog forward')}
								onclick={() => jog(motor.name, 1)}
								disabled={isMotorUsable(motor) === false}
							>
								+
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

	tr.selected td {
		background-color: #eee;
	}

	.center {
		text-align: center;
	}

	.number {
		font-variant-numeric: tabular-nums;
	}

	.hint {
		margin-top: 0;
	}

	.actions {
		margin-bottom: 8px;
	}

	button {
		margin-top: 0;
	}

	input[type='number'] {
		width: 80px;
		margin-right: 4px;
	}

	.status-ok {
		color: green;
	}

	.status-error {
		color: red;
	}
</style>

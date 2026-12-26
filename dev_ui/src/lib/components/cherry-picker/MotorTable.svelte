<script lang="ts">
	import {
		homeCherryPickerMotor,
		jogCherryPickerMotor,
		moveCherryPickerMotor,
		type CherryPickerMotor,
		type CherryPickerMotorName,
		type CherryPickerMotorUnit
	} from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// The cherry picker's motor table: select a row and press A or D to jog it, home one motor,
	// move it to a target, or jog it by its increment. The parent tab polls the motors.
	let {
		motors,
		busy = false,
		zGuard = true,
		moving = $bindable(false),
		onrefresh
	}: {
		// the rows to show, in order
		motors: CherryPickerMotor[];
		// another motion is running on the page or on the robot: every control waits
		busy?: boolean;
		// false lets X and Y move, and the gripper home, with Z lowered (this table's commands only)
		zGuard?: boolean;
		// true while one of this table's motions runs
		moving?: boolean;
		// reads the motors again once a motion ends
		onrefresh: () => Promise<void>;
	} = $props();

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

	let selectedMotor: CherryPickerMotorName | null = $state(null);
	// number inputs bind a number, or null while the field is empty
	let targets: Record<string, number | null> = $state({});
	let increments: Record<string, number | null> = $state({});

	// seed once: a field the user cleared reads null and must stay empty
	$effect(() => {
		for (const motor of motors) {
			if (!(motor.name in increments)) {
				increments[motor.name] = DEFAULT_INCREMENT[motor.unit];
			}
		}
	});

	function motorLabel(name: CherryPickerMotorName): string {
		switch (name) {
			case 'cp_x':
				return 'X';
			case 'cp_y':
				return 'Y';
			case 'cp_z':
				return 'Z';
			case 'cp_tube_gripper':
				return t('Tube gripper');
			case 'cp_revolute':
				return t('Revolute');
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
		return motor.homed === true ? t('Yes') : t('No');
	}

	function rangeLabel(motor: CherryPickerMotor): string {
		return `${motor.minimum} – ${motor.maximum} ${UNIT_LABEL[motor.unit]}`;
	}

	function parsedNumber(value: number | null | undefined): number | null {
		return typeof value === 'number' && Number.isFinite(value) ? value : null;
	}

	function isMotorUsable(motor: CherryPickerMotor): boolean {
		return motor.connected === true && moving === false && busy === false;
	}

	async function runMotion(motion: () => Promise<unknown>): Promise<void> {
		if (moving === true || busy === true) {
			return;
		}
		moving = true;
		try {
			await motion();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker motor did not move.'));
		} finally {
			moving = false;
			await onrefresh();
		}
	}

	function didClickMove(name: CherryPickerMotorName): void {
		const position = parsedNumber(targets[name]);
		if (position === null) {
			postToast('error', t('Enter a target position.'));
			return;
		}
		void runMotion(() => moveCherryPickerMotor(name, position, zGuard));
	}

	function jog(name: CherryPickerMotorName, direction: -1 | 1): void {
		const increment = parsedNumber(increments[name]);
		if (increment === null || increment <= 0) {
			postToast('error', t('Enter an increment above zero.'));
			return;
		}
		void runMotion(() => jogCherryPickerMotor(name, direction * increment, zGuard));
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
		// fields elsewhere on the page that are coordinates, not a jog target
		if (event.target instanceof Element && event.target.closest('[data-no-jog]') !== null) {
			return;
		}
		const motor = motors.find((candidate) => candidate.name === selectedMotor);
		if (motor === undefined || isMotorUsable(motor) === false) {
			return;
		}
		event.preventDefault();
		jog(motor.name, key === 'a' ? -1 : 1);
	}
</script>

<svelte:window onkeydown={didPressKey} />

<div class="scroll-x">
	<table>
		<thead>
			<tr>
				<th>{t('Jog')}</th>
				<th>{t('Motor')}</th>
				<th>{t('Connected')}</th>
				<th>{t('POSITION')}</th>
				<th>{t('Homed')}</th>
				<th>{t('Home')}</th>
				<th>{t('Range')}</th>
				<th>{t('Move to')}</th>
				<th>{t('Increment')}</th>
			</tr>
		</thead>
		<tbody>
			{#each motors as motor (motor.name)}
				<!-- any control in a row selects it, so A and D jog the motor being edited -->
				<tr class:selected={selectedMotor === motor.name} onfocusin={() => (selectedMotor = motor.name)}>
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
							<span class="status-ok">{t('Yes')}</span>
						{:else}
							<span class="status-error">{t('No')}</span>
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
								onclick={() => void runMotion(() => homeCherryPickerMotor(motor.name, zGuard))}
								disabled={isMotorUsable(motor) === false}
							>
								{t('Home')}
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
						<button type="button" onclick={() => didClickMove(motor.name)} disabled={isMotorUsable(motor) === false}>
							{t('Go')}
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
							aria-label={t('Jog back')}
							onclick={() => jog(motor.name, -1)}
							disabled={isMotorUsable(motor) === false}
						>
							−
						</button>
						<button
							type="button"
							title="D"
							aria-label={t('Jog forward')}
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

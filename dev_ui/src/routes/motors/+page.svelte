<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		getMotors,
		simulateMotorCrash,
		clearMotorAlarm,
		homeMotor,
		controlGripper,
		controlDoor,
		moveMotor,
		probeMotors,
		getMotorLimitSwitches,
		getMotorLimitSwitch,
		ApiError,
		apiFetch,
		type MotorList,
		type MotorLimitSwitchState,
		type MotorInfo,
		type GripperState,
		type DoorAction
	} from '$lib/api';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { t } from '$lib/i18n.svelte';
	import { orderSectionMoves, type MotorMove } from '$lib/motor-order';
	import { robotStatus } from '$lib/stores';
	import { createToastSource, postToast } from '$lib/toasts';

	let motors: MotorList | null = null;
	let isLoading = true;
	let activeMotor: string | null = null;
	let gripperAction: GripperState | null = null;
	let doorAction: DoorAction | null = null;
	let error = '';
	let message = '';

	let testResults: Record<string, 'ok' | 'err'> = {};
	let isTesting = false;
	let testingMotor: string | null = null;
	let isHomingAll = false;
	let moveTargets: Record<string, string> = {};
	let movingMotor: string | null = null;
	let isProbing = false;
	let sectionAction: string | null = null;
	let motorPositions: Record<string, string> = {};
	let limitSwitches: Record<string, MotorLimitSwitchState> = {};
	// The poll repeats every second, so a failing probe is one condition, not a toast per tick.
	const pollState = createToastSource('error');

	const POSITION_POLL_INTERVAL_MS = 1000;

	let activeAction: 'crash' | 'home' | 'clear' | null = null;

	function unitForMotor(motorName: string): string {
		if (motorName === 'rotate') {
			return 'deg';
		}

		return 'mm';
	}

	function motorLabel(motorName: string): string {
		return motorName.replace(/_/g, ' ');
	}

	function sectionLabel(sectionName: string): string {
		return sectionName === 'io' ? 'IO' : t(sectionName);
	}

	function positionLabelForMotor(motorName: string, position: string | undefined): string {
		if (position === undefined) {
			return '-';
		}

		return `${position} ${unitForMotor(motorName)}`;
	}

	function minLimitLabel(state: MotorLimitSwitchState | undefined): string {
		if (state === undefined || state.enabled === false) {
			return '-';
		}

		if (state.min_engaged === null) {
			return '?';
		}

		return state.min_engaged === true ? 'H' : 'L';
	}

	function gantryMotors(): MotorInfo[] {
		if (motors === null) {
			return [];
		}

		const toolMotors = motors.tool;

		return ['x_axis', 'y_axis']
			.map((motorName) => toolMotors.find((motor) => motor.name === motorName))
			.filter((motor): motor is MotorInfo => motor !== undefined);
	}

	function toolMotors(): MotorInfo[] {
		if (motors === null) {
			return [];
		}

		return motors.tool.filter((motor) => motor.name !== 'x_axis' && motor.name !== 'y_axis');
	}

	function ioMotors(): MotorInfo[] {
		if (motors === null) {
			return [];
		}

		return motors.io.filter((motor) => motor.name !== 'fridge_door');
	}

	function fridgeMotors(): MotorInfo[] {
		if (motors === null) {
			return [];
		}

		return motors.io.filter((motor) => motor.name === 'fridge_door');
	}

	function isActionDisabled(): boolean {
		return (
			activeMotor !== null ||
			movingMotor !== null ||
			gripperAction !== null ||
			doorAction !== null ||
			isTesting === true ||
			isHomingAll === true ||
			sectionAction !== null
		);
	}

	async function fetchMotors(): Promise<void> {
		try {
			motors = await getMotors();
			error = '';
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to load motors.');
		}
	}

	async function fetchPositions(): Promise<void> {
		if (isProbing === true) {
			return;
		}

		if (browser === true && document.visibilityState !== 'visible') {
			return;
		}

		isProbing = true;
		try {
			const result = await probeMotors();

			if (result.busy === true) {
				return;
			}
			pollState.report('');

			const nextPositions = { ...motorPositions };
			const nextTargets = { ...moveTargets };

			for (const r of result.results) {
				if (r.responsive === true && r.position_mm !== null) {
					const position = r.position_mm.toFixed(2);
					nextPositions[r.motor_name] = position;

					if (nextTargets[r.motor_name] === undefined) {
						nextTargets[r.motor_name] = position;
					}
				}
			}

			motorPositions = nextPositions;
			moveTargets = nextTargets;
		} catch (err) {
			// Key on the backend's English sentence: err.message is already localized, so a
			// language toggle would otherwise look like a new fault and revive a dismissed toast.
			pollState.report(
				err instanceof ApiError && typeof err.detail?.message === 'string'
					? err.detail.message
					: err instanceof Error
						? err.message
						: 'The motor positions could not be read.'
			);
		} finally {
			isProbing = false;
		}
	}

	async function fetchLimitSwitches(): Promise<void> {
		if (browser === true && document.visibilityState !== 'visible') {
			return;
		}

		try {
			const result = await getMotorLimitSwitches();
			const next: Record<string, MotorLimitSwitchState> = {};

			for (const state of result.results) {
				next[state.motor_name] = state;
			}

			limitSwitches = next;
		} catch {
			limitSwitches = {};
		}
	}

	// A motor without an enabled min limit switch has nothing to check.
	async function expectMinLimit(motorName: string, isHomed: boolean): Promise<void> {
		const state = await getMotorLimitSwitch(motorName);
		limitSwitches = { ...limitSwitches, [motorName]: state };

		if (state.enabled === false) {
			return;
		}

		if (state.min_engaged === null) {
			throw new Error(
				t('The {motor} min limit switch could not be read.', {
					motor: motorLabel(motorName)
				})
			);
		}

		if (state.min_engaged !== isHomed) {
			const expected = isHomed === true ? 'H' : 'L';

			throw new Error(
				isHomed === true
					? t('The {motor} min limit switch reads {state} after homing, expected {expected}.', {
							motor: motorLabel(motorName),
							state: minLimitLabel(state),
							expected
						})
					: t('The {motor} min limit switch reads {state} away from home, expected {expected}.', {
							motor: motorLabel(motorName),
							state: minLimitLabel(state),
							expected
						})
			);
		}
	}

	async function didClickCrash(motorName: string): Promise<void> {
		activeMotor = motorName;
		activeAction = 'crash';
		error = '';
		message = '';

		try {
			const result = await simulateMotorCrash(motorName);

			if (result.success === true) {
				message = t('Crash simulated for {motor}.', { motor: motorLabel(motorName) });
			} else {
				error = t('Failed to simulate crash for {motor}.', { motor: motorLabel(motorName) });
			}
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Crash failed for {motor}.', { motor: motorLabel(motorName) });
		} finally {
			activeMotor = null;
			activeAction = null;
		}
	}

	async function didClickClear(motorName: string): Promise<void> {
		activeMotor = motorName;
		activeAction = 'clear';
		error = '';
		message = '';

		try {
			const result = await clearMotorAlarm(motorName);

			if (result.success === true) {
				message = t('Alarm cleared for {motor}.', { motor: motorLabel(motorName) });
			} else {
				error = t('Failed to clear alarm for {motor}.', { motor: motorLabel(motorName) });
			}
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Clear alarm failed for {motor}.', { motor: motorLabel(motorName) });
		} finally {
			activeMotor = null;
			activeAction = null;
		}
	}

	async function didClickHome(motorName: string): Promise<void> {
		activeMotor = motorName;
		activeAction = 'home';
		error = '';
		message = '';

		try {
			const result = await homeMotor(motorName);

			if (result.success === true) {
				message = t('Homed {motor}.', { motor: motorLabel(motorName) });
			} else {
				error = t('Failed to home {motor}.', { motor: motorLabel(motorName) });
			}
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Home failed for {motor}.', { motor: motorLabel(motorName) });
		} finally {
			activeMotor = null;
			activeAction = null;
		}
	}

	async function didClickGripper(state: GripperState): Promise<void> {
		gripperAction = state;
		error = '';
		message = '';

		try {
			await controlGripper(state);
			message = t('Gripper {state}.', { state: t(state) });
		} catch (err) {
			error = err instanceof Error ? err.message : t('Gripper {state} failed.', { state: t(state) });
		} finally {
			gripperAction = null;
		}
	}

	async function didClickDoor(action: DoorAction): Promise<void> {
		doorAction = action;
		error = '';
		message = '';

		try {
			await controlDoor(action);
			message = t('Door {action} complete.', { action: t(action) });
		} catch (err) {
			error = err instanceof Error ? err.message : t('Door {action} failed.', { action: t(action) });
		} finally {
			doorAction = null;
		}
	}

	async function initialLoad(): Promise<void> {
		isLoading = true;

		try {
			await fetchMotors();
			await Promise.all([fetchPositions(), fetchLimitSwitches()]);
		} finally {
			isLoading = false;
		}
	}

	async function testSingleMotor(motorName: string): Promise<void> {
		testingMotor = motorName;

		try {
			// Far enough to release the min switch; on rotate it stays engaged past 3 deg.
			await moveMotor(motorName, 10);
			await expectMinLimit(motorName, false);
			await homeMotor(motorName);
			await expectMinLimit(motorName, true);
			testResults[motorName] = 'ok';
		} catch (err) {
			testResults[motorName] = 'err';
			postToast(
				'error',
				err instanceof Error
					? err.message
					: t('The {motor} test failed.', { motor: motorLabel(motorName) })
			);
		}
	}

	async function testGripper(): Promise<void> {
		testingMotor = 'gripper';

		try {
			await controlGripper('grip');
			await controlGripper('release');
			testResults['gripper'] = 'ok';
		} catch (err) {
			testResults['gripper'] = 'err';
			postToast('error', err instanceof Error ? err.message : t('The gripper test failed.'));
		}
	}

	function clearTestResult(motorName: string): void {
		const nextResults = { ...testResults };
		delete nextResults[motorName];
		testResults = nextResults;
	}

	async function didClickTestMotor(motorName: string): Promise<void> {
		isTesting = true;
		clearTestResult(motorName);
		error = '';
		message = '';

		try {
			await testSingleMotor(motorName);
			message = t('The {motor} test is complete.', { motor: motorLabel(motorName) });
		} finally {
			testingMotor = null;
			isTesting = false;
		}
	}

	async function didClickTestGripper(): Promise<void> {
		isTesting = true;
		clearTestResult('gripper');
		error = '';
		message = '';

		try {
			await testGripper();
			message = t('Gripper test complete.');
		} finally {
			testingMotor = null;
			isTesting = false;
		}
	}

	async function didClickTestAll(): Promise<void> {
		if (motors === null) {
			return;
		}

		isTesting = true;
		testResults = {};
		error = '';
		message = '';

		const allMotors = [...motors.io, ...motors.tool];

		for (const motor of allMotors) {
			await testSingleMotor(motor.name);
		}

		await testGripper();

		testingMotor = null;
		isTesting = false;
		message = t('Test complete.');
	}

	async function didClickHomeAll(): Promise<void> {
		isHomingAll = true;
		error = '';
		message = '';

		try {
			await apiFetch('/robot/commands', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ command: 'home' })
			});
			message = t('Home command sent.');
		} catch (err) {
			error = err instanceof Error ? err.message : t('Home command failed.');
		} finally {
			isHomingAll = false;
		}
	}

	async function didClickHomeSection(
		sectionName: string,
		sectionMotors: MotorInfo[]
	): Promise<void> {
		sectionAction = `${sectionName}:home`;
		error = '';
		message = '';

		try {
			for (const motor of sectionMotors) {
				activeMotor = motor.name;
				activeAction = 'home';
				const result = await homeMotor(motor.name);

				if (result.success !== true) {
					error = t('Failed to home {motor}.', { motor: motorLabel(motor.name) });
					return;
				}
			}

			message = t('Homed the {section} motors.', { section: sectionLabel(sectionName) });
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Homing the {section} motors failed.', { section: sectionLabel(sectionName) });
		} finally {
			activeMotor = null;
			activeAction = null;
			sectionAction = null;
		}
	}

	// Recover opens the fingers and withdraws the tool without homing, then homes only the axes
	// the robot reports as having lost position.
	async function didClickRecoverTool(): Promise<void> {
		sectionAction = 'tool:recover';
		error = '';
		message = '';
		const axes = $robotStatus?.needs_home_axes ?? [];

		try {
			await apiFetch('/robot/commands', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(
					axes.length > 0 ? { command: 'recover', axes } : { command: 'recover' }
				)
			});
			message = t('Recover command sent.');
		} catch (err) {
			error = err instanceof Error ? err.message : t('Recover command failed.');
		} finally {
			sectionAction = null;
		}
	}

	async function didClickMoveSection(
		sectionName: string,
		sectionMotors: MotorInfo[]
	): Promise<void> {
		const targets: MotorMove[] = [];

		for (const motor of sectionMotors) {
			const targetValue = moveTargets[motor.name];

			if (targetValue === undefined || targetValue === '') {
				error = t('Enter a position for {motor}.', { motor: motorLabel(motor.name) });
				return;
			}

			const positionMm = parseFloat(targetValue);

			if (Number.isNaN(positionMm) === true) {
				error = t('Invalid position value for {motor}.', { motor: motorLabel(motor.name) });
				return;
			}

			targets.push({ name: motor.name, positionMm });
		}

		const currentMm: Record<string, number | undefined> = {};

		for (const [name, position] of Object.entries(motorPositions)) {
			currentMm[name] = parseFloat(position);
		}

		const ordered = orderSectionMoves(targets, currentMm);

		if ('unknown' in ordered) {
			error = t('The {motor} position is unknown. Wait for the position readout.', {
				motor: motorLabel(ordered.unknown)
			});
			return;
		}

		sectionAction = `${sectionName}:move`;
		error = '';
		message = '';

		try {
			for (const target of ordered) {
				movingMotor = target.name;
				const result = await moveMotor(target.name, target.positionMm);

				if (result.success !== true) {
					error = t('Failed to move {motor}.', { motor: motorLabel(target.name) });
					return;
				}
			}

			message = t('Moved the {section} motors.', { section: sectionLabel(sectionName) });
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Moving the {section} motors failed.', { section: sectionLabel(sectionName) });
		} finally {
			movingMotor = null;
			sectionAction = null;
		}
	}

	async function didClickMove(motorName: string): Promise<void> {
		const targetValue = moveTargets[motorName];

		if (targetValue === undefined || targetValue === '') {
			error = t('Enter a position for {motor}.', { motor: motorLabel(motorName) });
			return;
		}

		const positionMm = parseFloat(targetValue);

		if (Number.isNaN(positionMm) === true) {
			error = t('Invalid position value for {motor}.', { motor: motorLabel(motorName) });
			return;
		}

		movingMotor = motorName;
		error = '';
		message = '';

		try {
			const result = await moveMotor(motorName, positionMm);

			if (result.success === true) {
				message = t('Moved {motor} to {position} {unit}.', {
					motor: motorLabel(motorName),
					position: positionMm,
					unit: unitForMotor(motorName)
				});
			} else {
				error = t('Failed to move {motor}.', { motor: motorLabel(motorName) });
			}
		} catch (err) {
			error =
				err instanceof Error
					? err.message
					: t('Move failed for {motor}.', { motor: motorLabel(motorName) });
		} finally {
			movingMotor = null;
		}
	}

	function didInputTarget(motorName: string, event: Event): void {
		const target = event.target as HTMLInputElement;
		moveTargets[motorName] = target.value;
	}

	onMount(function () {
		if (browser === false) {
			return;
		}

		void initialLoad();

		const didChangeVisibility = (): void => {
			if (document.visibilityState === 'visible') {
				void fetchPositions();
				void fetchLimitSwitches();
			}
		};

		const interval = setInterval(() => {
			void fetchPositions();
			void fetchLimitSwitches();
		}, POSITION_POLL_INTERVAL_MS);

		document.addEventListener('visibilitychange', didChangeVisibility);

		return () => {
			clearInterval(interval);
			document.removeEventListener('visibilitychange', didChangeVisibility);
			pollState.release();
		};
	});
</script>

<svelte:head>
	<title>{t('Motors • Openshelf')}</title>
</svelte:head>

{#if isLoading === true}
	<p>{t('loading motors...')}</p>
{:else if motors !== null}
	<div class="actions">
		<button
			type="button"
			on:click={didClickTestAll}
			disabled={isTesting === true ||
				activeMotor !== null ||
				movingMotor !== null ||
				isHomingAll === true}
		>
			{t('TEST ALL')}
		</button>
		<button
			type="button"
			on:click={didClickHomeAll}
			disabled={isHomingAll === true ||
				activeMotor !== null ||
				movingMotor !== null ||
				isTesting === true}
		>
			{t('HOME ALL')}
		</button>
	</div>

	<div class="scroll-x motor-table-scroll">
		<table class="motor-table">
			<thead>
				<tr>
					<th colspan="7">
						<div class="section-heading">
							<span>{t('gantry motors')}</span>
							<span>
								<button
									type="button"
									on:click={() => didClickHomeSection('gantry', gantryMotors())}
									disabled={isActionDisabled()}>{t('HOME')}</button
								>
								<button
									type="button"
									on:click={() => didClickMoveSection('gantry', gantryMotors())}
									disabled={isActionDisabled()}>{t('MOVE')}</button
								>
							</span>
						</div>
					</th>
				</tr>
				<tr>
					<th>{t('id')}</th>
					<th>{t('motor')}</th>
					<th>{t('status')}</th>
					<th>{t('min')}</th>
					<th>{t('POSITION')}</th>
					<th>{t('move to')}</th>
					<th>{t('actions')}</th>
				</tr>
			</thead>
			<tbody>
				{#each gantryMotors() as motor (motor.name)}
					<tr>
						<td class="motor-id">{motor.motor_id}</td>
						<td>{motor.name}</td>
						<td>
							{#if testingMotor === motor.name}
								<span class="status-testing">{t('TEST')}</span>
							{:else if testResults[motor.name] === 'ok'}
								<span class="status-ok">{t('OK')}</span>
							{:else if testResults[motor.name] === 'err'}
								<span class="status-error">{t('ERR')}</span>
							{:else}
								<span class="status-unknown">-</span>
							{/if}
						</td>
						<td>{minLimitLabel(limitSwitches[motor.name])}</td>
						<td>{positionLabelForMotor(motor.name, motorPositions[motor.name])}</td>
						<td>
							<input
								type="number"
								step="0.1"
								placeholder={unitForMotor(motor.name)}
								value={moveTargets[motor.name] ?? ''}
								on:input={(e) => didInputTarget(motor.name, e)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							/>
							<button
								type="button"
								on:click={() => didClickMove(motor.name)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							>
								{t('go')}
							</button>
						</td>
						<td>
							<button
								type="button"
								on:click={() => didClickTestMotor(motor.name)}
								disabled={isActionDisabled()}
							>
								{t('TEST')}
							</button>
							<button
								type="button"
								on:click={() => didClickHome(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									doorAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('home')}
							</button>
							<button
								type="button"
								on:click={() => didClickCrash(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									doorAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('crash')}
							</button>
							<button
								type="button"
								on:click={() => didClickClear(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									doorAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('clear alarm')}
							</button>
						</td>
					</tr>
				{/each}
			</tbody>
		</table>
	</div>

	<div class="scroll-x motor-table-scroll">
		<table class="motor-table">
			<thead>
				<tr>
					<th colspan="7">
						<div class="section-heading">
							<span>{t('tool motors')}</span>
							<span>
								<button
									type="button"
									on:click={() => didClickHomeSection('tool', toolMotors())}
									disabled={isActionDisabled()}>{t('HOME')}</button
								>
								<button
									type="button"
									on:click={() => didClickMoveSection('tool', toolMotors())}
									disabled={isActionDisabled()}>{t('MOVE')}</button
								>
								<button type="button" on:click={didClickRecoverTool} disabled={isActionDisabled()}
									>{t('RECOVER')}</button
								>
							</span>
						</div>
					</th>
				</tr>
				<tr>
					<th>{t('id')}</th>
					<th>{t('motor')}</th>
					<th>{t('status')}</th>
					<th>{t('min')}</th>
					<th>{t('POSITION')}</th>
					<th>{t('move to')}</th>
					<th>{t('actions')}</th>
				</tr>
			</thead>
			<tbody>
				{#each toolMotors() as motor (motor.name)}
					<tr>
						<td class="motor-id">{motor.motor_id}</td>
						<td>{motor.name}</td>
						<td>
							{#if testingMotor === motor.name}
								<span class="status-testing">{t('TEST')}</span>
							{:else if testResults[motor.name] === 'ok'}
								<span class="status-ok">{t('OK')}</span>
							{:else if testResults[motor.name] === 'err'}
								<span class="status-error">{t('ERR')}</span>
							{:else}
								<span class="status-unknown">-</span>
							{/if}
						</td>
						<td>{minLimitLabel(limitSwitches[motor.name])}</td>
						<td>{positionLabelForMotor(motor.name, motorPositions[motor.name])}</td>
						<td>
							<input
								type="number"
								step="0.1"
								placeholder={unitForMotor(motor.name)}
								value={moveTargets[motor.name] ?? ''}
								on:input={(e) => didInputTarget(motor.name, e)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							/>
							<button
								type="button"
								on:click={() => didClickMove(motor.name)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							>
								{t('go')}
							</button>
						</td>
						<td>
							<button
								type="button"
								on:click={() => didClickTestMotor(motor.name)}
								disabled={isActionDisabled()}
							>
								{t('TEST')}
							</button>
							<button
								type="button"
								on:click={() => didClickHome(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('home')}
							</button>
							<button
								type="button"
								on:click={() => didClickCrash(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('crash')}
							</button>
							<button
								type="button"
								on:click={() => didClickClear(motor.name)}
								disabled={activeMotor !== null ||
									gripperAction !== null ||
									movingMotor !== null ||
									isTesting === true}
							>
								{t('clear alarm')}
							</button>
						</td>
					</tr>
				{/each}
				<tr>
					<td class="motor-id">9</td>
					<td>{t('gripper')}</td>
					<td>
						{#if testingMotor === 'gripper'}
							<span class="status-testing">{t('TEST')}</span>
						{:else if testResults['gripper'] === 'ok'}
							<span class="status-ok">{t('OK')}</span>
						{:else if testResults['gripper'] === 'err'}
							<span class="status-error">{t('ERR')}</span>
						{:else}
							<span class="status-unknown">-</span>
						{/if}
					</td>
					<td>-</td>
					<td>-</td>
					<td>-</td>
					<td>
						<button type="button" on:click={didClickTestGripper} disabled={isActionDisabled()}>
							{t('TEST')}
						</button>
						<button
							type="button"
							on:click={() => didClickGripper('grip')}
							disabled={gripperAction !== null ||
								activeMotor !== null ||
								movingMotor !== null ||
								isTesting === true}
						>
							{t('grip')}
						</button>
						<button
							type="button"
							on:click={() => didClickGripper('release')}
							disabled={gripperAction !== null ||
								activeMotor !== null ||
								movingMotor !== null ||
								isTesting === true}
						>
							{t('release')}
						</button>
					</td>
				</tr>
			</tbody>
		</table>
	</div>

	<div class="scroll-x motor-table-scroll">
		<table class="motor-table">
			<thead>
				<tr>
					<th colspan="7">
						<div class="section-heading">
							<span>{t('io motors')}</span>
							<span>
								<button
									type="button"
									on:click={() => didClickHomeSection('io', ioMotors())}
									disabled={isActionDisabled()}>{t('HOME')}</button
								>
								<button
									type="button"
									on:click={() => didClickMoveSection('io', ioMotors())}
									disabled={isActionDisabled()}>{t('MOVE')}</button
								>
							</span>
						</div>
					</th>
				</tr>
				<tr>
					<th>{t('id')}</th>
					<th>{t('motor')}</th>
					<th>{t('status')}</th>
					<th>{t('min')}</th>
					<th>{t('POSITION')}</th>
					<th>{t('move to')}</th>
				</tr>
			</thead>
			<tbody>
				{#each ioMotors() as motor (motor.name)}
					<tr>
						<td class="motor-id">{motor.motor_id}</td>
						<td>{motor.name}</td>
						<td>
							{#if testingMotor === motor.name}
								<span class="status-testing">{t('TEST')}</span>
							{:else if testResults[motor.name] === 'ok'}
								<span class="status-ok">{t('OK')}</span>
							{:else if testResults[motor.name] === 'err'}
								<span class="status-error">{t('ERR')}</span>
							{:else}
								<span class="status-unknown">-</span>
							{/if}
						</td>
						<td>{minLimitLabel(limitSwitches[motor.name])}</td>
						<td>{positionLabelForMotor(motor.name, motorPositions[motor.name])}</td>
						<td>
							<input
								type="number"
								step="0.1"
								placeholder="mm"
								value={moveTargets[motor.name] ?? ''}
								on:input={(e) => didInputTarget(motor.name, e)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							/>
							<button
								type="button"
								on:click={() => didClickMove(motor.name)}
								disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
							>
								{t('go')}
							</button>
						</td>
						{#if motor.name !== 'door'}
							<td>
								<button
									type="button"
									on:click={() => didClickTestMotor(motor.name)}
									disabled={isActionDisabled()}>{t('TEST')}</button
								>
								<button
									type="button"
									on:click={() => didClickHome(motor.name)}
									disabled={activeMotor !== null ||
										doorAction !== null ||
										movingMotor !== null ||
										isTesting === true}
								>
									{t('home')}
								</button>
								<button
									type="button"
									on:click={() => didClickCrash(motor.name)}
									disabled={activeMotor !== null ||
										doorAction !== null ||
										movingMotor !== null ||
										isTesting === true}
								>
									{t('crash')}
								</button>
								<button
									type="button"
									on:click={() => didClickClear(motor.name)}
									disabled={activeMotor !== null ||
										doorAction !== null ||
										movingMotor !== null ||
										isTesting === true}
								>
									{t('clear alarm')}
								</button>
							</td>
						{/if}
					</tr>
					{#if motor.name === 'door'}
						<tr>
							<td colspan="6">
								<div class="door-actions">
									<button
										type="button"
										on:click={() => didClickTestMotor('door')}
										disabled={isActionDisabled()}>{t('TEST')}</button
									>
									<button
										type="button"
										on:click={() => didClickHome('door')}
										disabled={activeMotor !== null ||
											doorAction !== null ||
											movingMotor !== null ||
											isTesting === true}>{t('home')}</button
									>
									<button
										type="button"
										on:click={() => didClickCrash('door')}
										disabled={activeMotor !== null ||
											doorAction !== null ||
											movingMotor !== null ||
											isTesting === true}>{t('crash')}</button
									>
									<button
										type="button"
										on:click={() => didClickClear('door')}
										disabled={activeMotor !== null ||
											doorAction !== null ||
											movingMotor !== null ||
											isTesting === true}>{t('clear alarm')}</button
									>
									<button
										type="button"
										on:click={() => didClickDoor('open')}
										disabled={doorAction !== null ||
											activeMotor !== null ||
											movingMotor !== null ||
											isTesting === true}>{t('open')}</button
									>
									<button
										type="button"
										on:click={() => didClickDoor('close')}
										disabled={doorAction !== null ||
											activeMotor !== null ||
											movingMotor !== null ||
											isTesting === true}>{t('close')}</button
									>
								</div>
							</td>
						</tr>
					{/if}
				{/each}
			</tbody>
		</table>
	</div>

	{#if fridgeMotors().length > 0}
		<div class="scroll-x motor-table-scroll">
			<table class="motor-table">
				<thead>
					<tr>
						<th colspan="7">
							<div class="section-heading">
								<span>{t('FRIDGE MOTORS')}</span>
								<span>
									<button
										type="button"
										on:click={() => didClickHomeSection('fridge', fridgeMotors())}
										disabled={isActionDisabled()}>{t('HOME')}</button
									>
									<button
										type="button"
										on:click={() => didClickMoveSection('fridge', fridgeMotors())}
										disabled={isActionDisabled()}>{t('MOVE')}</button
									>
								</span>
							</div>
						</th>
					</tr>
					<tr>
						<th>{t('id')}</th>
						<th class="motor-name">{t('motor')}</th>
						<th>{t('status')}</th>
						<th>{t('min')}</th>
						<th class="position-column">{t('POSITION')}</th>
						<th>{t('move to')}</th>
						<th>{t('actions')}</th>
					</tr>
				</thead>
				<tbody>
					{#each fridgeMotors() as motor (motor.name)}
						<tr>
							<td class="motor-id">{motor.motor_id}</td>
							<td class="motor-name">{motor.name}</td>
							<td>
								{#if testingMotor === motor.name}
									<span class="status-testing">{t('TEST')}</span>
								{:else if testResults[motor.name] === 'ok'}
									<span class="status-ok">{t('OK')}</span>
								{:else if testResults[motor.name] === 'err'}
									<span class="status-error">{t('ERR')}</span>
								{:else}
									<span class="status-unknown">-</span>
								{/if}
							</td>
							<td>{minLimitLabel(limitSwitches[motor.name])}</td>
							<td class="position-column"
								>{positionLabelForMotor(motor.name, motorPositions[motor.name])}</td
							>
							<td>
								<input
									type="number"
									step="0.1"
									placeholder={unitForMotor(motor.name)}
									value={moveTargets[motor.name] ?? ''}
									on:input={(e) => didInputTarget(motor.name, e)}
									disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
								/>
								<button
									type="button"
									on:click={() => didClickMove(motor.name)}
									disabled={movingMotor !== null || activeMotor !== null || isTesting === true}
								>
									{t('go')}
								</button>
							</td>
							<td>
								<button
									type="button"
									on:click={() => didClickTestMotor(motor.name)}
									disabled={isActionDisabled()}>{t('TEST')}</button
								>
								<button
									type="button"
									on:click={() => didClickHome(motor.name)}
									disabled={isActionDisabled()}>{t('home')}</button
								>
								<button
									type="button"
									on:click={() => didClickCrash(motor.name)}
									disabled={isActionDisabled()}>{t('crash')}</button
								>
								<button
									type="button"
									on:click={() => didClickClear(motor.name)}
									disabled={isActionDisabled()}>{t('clear alarm')}</button
								>
							</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}

	{#if message !== ''}
		<StatusMessage {message} />
	{/if}

	{#if error !== ''}
		<ErrorMessage message={error} />
	{/if}
{:else if error !== ''}
	<ErrorMessage message={error} />
{/if}

<style>
	.actions {
		margin-bottom: 1.5rem;
		gap: 1em;
		display: flex;
	}

	td {
		white-space: nowrap;
	}

	.motor-table-scroll + .motor-table-scroll {
		margin-top: 1.5em;
	}

	.section-heading {
		display: flex;
		justify-content: space-between;
		align-items: center;
	}

	.section-heading span:last-child {
		display: flex;
		gap: 0.5rem;
	}

	.door-actions {
		display: flex;
		gap: 0.5rem;
	}

	button {
		margin-top: 0;
	}

	input[type='number'] {
		width: 80px;
		margin-right: 4px;
	}

	.motor-id {
		text-align: center;
		color: #666;
		font-variant-numeric: tabular-nums;
	}

	.status-ok {
		color: green;
	}

	.status-error {
		color: red;
	}

	.status-unknown {
		color: gray;
	}

	.status-testing {
		color: orange;
	}
</style>

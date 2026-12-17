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
		isRobotCrashedError,
		isToolNotRetractedError,
		type MotorList,
		type MotorLimitSwitchState,
		type MotorInfo,
		type GripperState,
		type DoorAction
	} from '$lib/api';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import LaserRepair from '$lib/components/LaserRepair.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { t } from '$lib/i18n.svelte';
	import {
		extendedToolAxes,
		orderSectionMoves,
		runMotorTests,
		type MotorMove,
		type MotorTestOutcome
	} from '$lib/motor-order';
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

	type YAction = 'move' | 'home';
	const CANCELLED = Symbol('cancelled');
	const CRASH_CANCELLED = Symbol('crash-cancelled');
	let toolDialog: HTMLDialogElement | undefined;
	let toolDialogAxes: string[] = [];
	let toolDialogAction: YAction = 'move';
	let resolveToolDialog: ((confirmed: boolean) => void) | null = null;
	let crashDialog: HTMLDialogElement | undefined;
	let crashDialogTarget = '';
	let resolveCrashDialog: ((confirmed: boolean) => void) | null = null;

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

	function configuredToolMotors(): string[] {
		return motors === null ? [] : motors.tool.map((motor) => motor.name);
	}

	// A fresh read, not the 1s poll: right after Z or the stage homes the poll can still show
	// them out. An axis the read cannot answer for drops out and so counts as extended.
	async function extendedAxesNow(): Promise<string[]> {
		const currentMm: Record<string, number | undefined> = {};

		for (const [name, position] of Object.entries(motorPositions)) {
			currentMm[name] = parseFloat(position);
		}

		try {
			const probe = await probeMotors();

			if (probe.busy === false) {
				for (const r of probe.results) {
					currentMm[r.motor_name] =
						r.responsive === true && r.position_mm !== null ? r.position_mm : undefined;
				}
			}
		} catch {
			// Keep the last poll; the backend guard still refuses an unsafe move.
		}

		return extendedToolAxes(configuredToolMotors(), currentMm, $robotStatus?.needs_home_axes ?? []);
	}

	function askExtendedTool(axes: string[], action: YAction): Promise<boolean> {
		if (toolDialog === undefined) {
			return Promise.resolve(false);
		}

		toolDialogAxes = axes;
		toolDialogAction = action;
		const dialog = toolDialog;

		return new Promise((resolve) => {
			resolveToolDialog = resolve;
			dialog.showModal();
		});
	}

	function closeToolDialog(confirmed: boolean): void {
		const resolve = resolveToolDialog;
		resolveToolDialog = null;

		if (toolDialog?.open === true) {
			toolDialog.close();
		}

		resolve?.(confirmed);
	}

	function didClickToolDialog(event: MouseEvent): void {
		if (event.target === toolDialog) {
			closeToolDialog(false);
		}
	}

	// false: Y may move without bypassing the backend guard; true: the developer confirmed
	// moving Y with the tool out.
	async function confirmToolClearance(action: YAction): Promise<boolean | typeof CANCELLED> {
		const axes = await extendedAxesNow();

		if (axes.length === 0) {
			return false;
		}

		return (await askExtendedTool(axes, action)) === true ? true : CANCELLED;
	}

	// The backend knows what the page cannot (an untrusted position), so its refusal asks too.
	async function runYAxis<T>(
		allow: boolean,
		action: YAction,
		run: (allow: boolean) => Promise<T>
	): Promise<T | typeof CANCELLED> {
		try {
			return await run(allow);
		} catch (err) {
			if (allow === true || isToolNotRetractedError(err) === false) {
				throw err;
			}

			const axes = await extendedAxesNow();
			const named = axes.length > 0 ? axes : extendedToolAxes(configuredToolMotors(), {}, []);

			if ((await askExtendedTool(named, action)) === false) {
				return CANCELLED;
			}

			return run(true);
		}
	}

	async function withToolClearance<T>(
		motorName: string,
		action: YAction,
		run: (allow: boolean) => Promise<T>
	): Promise<T | typeof CANCELLED> {
		if (motorName !== 'y_axis') {
			return run(false);
		}

		const allow = await confirmToolClearance(action);

		if (allow === CANCELLED) {
			return CANCELLED;
		}

		return runYAxis(allow, action, run);
	}

	function askCrashedMotion(target: string): Promise<boolean> {
		const dialog = crashDialog;

		if (dialog === undefined) {
			return Promise.resolve(false);
		}

		crashDialogTarget = target;

		return new Promise((resolve) => {
			resolveCrashDialog = resolve;
			dialog.showModal();
		});
	}

	function closeCrashDialog(confirmed: boolean): void {
		const resolve = resolveCrashDialog;
		resolveCrashDialog = null;

		if (crashDialog?.open === true) {
			crashDialog.close();
		}

		resolve?.(confirmed);
	}

	// A crashed robot refuses manual motion; the operator may confirm a deliberate jog out of it.
	async function withCrashConfirmation<T>(
		target: string,
		run: (allowCrashed: boolean) => Promise<T>
	): Promise<T | typeof CRASH_CANCELLED> {
		try {
			return await run(false);
		} catch (err) {
			if (isRobotCrashedError(err) === false) {
				throw err;
			}

			if ((await askCrashedMotion(target)) === false) {
				return CRASH_CANCELLED;
			}

			return run(true);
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
			const result = await withToolClearance(motorName, 'home', (allow) =>
				homeMotor(motorName, { allowExtendedTool: allow })
			);

			if (result === CANCELLED) {
				message = t('Cancelled. The y axis did not move.');
			} else if (result.success === true) {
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
			const result =
				action === 'home'
					? await controlDoor(action)
					: await withCrashConfirmation(t('door'), (allowCrashed) =>
							controlDoor(action, { allowCrashed })
						);

			message =
				result === CRASH_CANCELLED
					? t('Cancelled. The motor did not move.')
					: t('Door {action} complete.', { action: t(action) });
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

	async function testSingleMotor(motorName: string): Promise<MotorTestOutcome> {
		testingMotor = motorName;

		try {
			const result = await withToolClearance(motorName, 'move', async (allow) => {
				const options = { allowExtendedTool: allow };
				// Far enough to release the min switch; on rotate it stays engaged past 3 deg.
				await moveMotor(motorName, 10, options);
				await expectMinLimit(motorName, false);
				await homeMotor(motorName, options);
				await expectMinLimit(motorName, true);
			});

			if (result === CANCELLED) {
				return 'cancelled';
			}

			testResults[motorName] = 'ok';
			return 'ok';
		} catch (err) {
			testResults[motorName] = 'err';
			postToast(
				'error',
				err instanceof Error
					? err.message
					: t('The {motor} test failed.', { motor: motorLabel(motorName) })
			);
			return 'err';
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
			message =
				(await testSingleMotor(motorName)) === 'cancelled'
					? t('Cancelled. The y axis did not move.')
					: t('The {motor} test is complete.', { motor: motorLabel(motorName) });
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

		try {
			const stopped = await runMotorTests(
				[...motors.io, ...motors.tool].map((motor) => motor.name),
				testSingleMotor
			);

			if (stopped !== null) {
				if (stopped.outcome === 'cancelled') {
					message = t('Cancelled. The y axis did not move.');
				} else {
					postToast(
						'error',
						t('TEST ALL stopped because the {motor} test failed.', {
							motor: motorLabel(stopped.stoppedAt)
						})
					);
				}
				return;
			}

			await testGripper();
			message = t('Test complete.');
		} finally {
			testingMotor = null;
			isTesting = false;
		}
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
			// Asked before the first motor so Cancel leaves the whole section still.
			let allowY = false;

			if (sectionMotors.some((motor) => motor.name === 'y_axis')) {
				const decision = await confirmToolClearance('home');

				if (decision === CANCELLED) {
					message = t('Cancelled. The y axis did not move.');
					return;
				}
				allowY = decision;
			}

			for (const motor of sectionMotors) {
				activeMotor = motor.name;
				activeAction = 'home';
				const result =
					motor.name === 'y_axis'
						? await runYAxis(allowY, 'home', (allow) =>
								homeMotor(motor.name, { allowExtendedTool: allow })
							)
						: await homeMotor(motor.name);

				if (result === CANCELLED) {
					message = t('Cancelled. The y axis did not move.');
					return;
				}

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
			let allowY = false;

			if (ordered.some((target) => target.name === 'y_axis')) {
				const decision = await confirmToolClearance('move');

				if (decision === CANCELLED) {
					message = t('Cancelled. The y axis did not move.');
					return;
				}
				allowY = decision;
			}

			for (const target of ordered) {
				movingMotor = target.name;
				const result =
					target.name === 'y_axis'
						? await runYAxis(allowY, 'move', (allow) =>
								moveMotor(target.name, target.positionMm, { allowExtendedTool: allow })
							)
						: await moveMotor(target.name, target.positionMm);

				if (result === CANCELLED) {
					message = t('Cancelled. The y axis did not move.');
					return;
				}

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
			const result = await withCrashConfirmation(t(motorLabel(motorName)), (allowCrashed) =>
				withToolClearance(motorName, 'move', (allow) =>
					moveMotor(motorName, positionMm, { allowExtendedTool: allow, allowCrashed })
				)
			);

			if (result === CRASH_CANCELLED) {
				message = t('Cancelled. The motor did not move.');
			} else if (result === CANCELLED) {
				message = t('Cancelled. The y axis did not move.');
			} else if (result.success === true) {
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
				isHomingAll === true ||
				$robotStatus?.gripper_activation_pending === true}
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
								<button
									type="button"
									on:click={didClickRecoverTool}
									disabled={isActionDisabled() || $robotStatus?.tray_on_tool === true}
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
						<button
							type="button"
							on:click={didClickTestGripper}
							disabled={isActionDisabled() || $robotStatus?.gripper_activation_pending === true}
						>
							{t('TEST')}
						</button>
						<button
							type="button"
							on:click={() => didClickGripper('grip')}
							disabled={gripperAction !== null ||
								activeMotor !== null ||
								movingMotor !== null ||
								isTesting === true ||
								$robotStatus?.gripper_activation_pending === true}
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

	<LaserRepair
		disabled={activeMotor !== null ||
			movingMotor !== null ||
			gripperAction !== null ||
			doorAction !== null ||
			isTesting === true ||
			isHomingAll === true ||
			sectionAction !== null}
	/>

	{#if message !== ''}
		<StatusMessage {message} />
	{/if}

	{#if error !== ''}
		<ErrorMessage message={error} />
	{/if}
{:else if error !== ''}
	<ErrorMessage message={error} />
{/if}

<dialog
	class="tool-dialog"
	bind:this={toolDialog}
	on:click={didClickToolDialog}
	on:close={() => closeToolDialog(false)}
>
	<p class="dialog-title">
		{t('tool not retracted')}: {toolDialogAxes.map((axis) => t(motorLabel(axis))).join(', ')}
	</p>
	<div class="dialog-actions">
		<button type="button" on:click={() => closeToolDialog(false)}>{t('cancel')}</button>
		<div class="dialog-spacer"></div>
		<button type="button" on:click={() => closeToolDialog(true)}>
			{toolDialogAction === 'home' ? t('home y anyway') : t('move y anyway')}
		</button>
	</div>
</dialog>

<dialog
	class="tool-dialog"
	bind:this={crashDialog}
	on:click={(event) => event.target === crashDialog && closeCrashDialog(false)}
	on:close={() => closeCrashDialog(false)}
>
	<p class="dialog-title">{t('The robot is crashed. Move {target} only to free it.', { target: crashDialogTarget })}</p>
	<div class="dialog-actions">
		<button type="button" on:click={() => closeCrashDialog(false)}>{t('cancel')}</button>
		<div class="dialog-spacer"></div>
		<button type="button" on:click={() => closeCrashDialog(true)}>{t('move anyway')}</button>
	</div>
</dialog>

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

	.tool-dialog {
		margin: auto;
		min-width: 24em;
		max-width: min(36em, 90vw);
		padding: 1.5em;
		border: 2px solid black;
		box-shadow: 4px 4px 0 rgba(0, 0, 0, 0.25);
		text-transform: uppercase;
	}

	.tool-dialog::backdrop {
		background-color: rgba(0, 0, 0, 0.4);
	}

	.dialog-title {
		margin: 0;
	}

	.dialog-actions {
		display: flex;
		gap: 1em;
		align-items: center;
		margin-top: 1.5em;
	}

	.dialog-spacer {
		flex: 1;
	}
</style>

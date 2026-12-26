<script lang="ts">
	import { getCherryPickerHoming, homeCherryPickerMotor, homeMotor, homeRobot, type CherryPickerMotorName } from '$lib/api';
	import { orderForHoming } from '$lib/motor-order';
	import { robotInit, robotStatus } from '$lib/stores';
	import { createToastSource, postToast, type ToastAction } from '$lib/toasts';
	import { errorText, t } from '$lib/i18n.svelte';

	// The global /robot/status stream is the single source of truth: a motor
	// crash publishes a snapshot with needs_home + needs_home_axes immediately,
	// and a successful home clears the flag and republishes.
	const robotNeedsHome = $derived($robotStatus?.needs_home === true);
	const robotMotors = $derived(robotNeedsHome ? ($robotStatus?.needs_home_axes ?? []) : []);
	// The cherry picker's unhomed motors join the list. They stay out of needs_home_axes, which
	// the worker's recovery reads as LB4A axes; the cherry picker reports its own.
	const CHERRY_PICKER_POLL_MS = 3000;
	let cherryPickerUnhomed = $state<string[]>([]);
	const needsHome = $derived(robotNeedsHome || cherryPickerUnhomed.length > 0);
	const motors = $derived(orderForHoming([...robotMotors, ...cherryPickerUnhomed]));
	const reason = $derived($robotStatus?.needs_home_reason ?? '');
	const motorsKey = $derived(motors.length > 0 ? motors.join(':') : `reason:${reason}`);
	const message = $derived(motors.length === 1 ? t('A motor needs homing.') : t('Motors need homing.'));

	// Every motor home reports a homing phase on the init progress stream, whoever started it
	// (this toast, the motors page, a home or recover command, the kiosk), and ends it with
	// ready or failed.
	const trackerHoming = $derived(
		($robotInit?.components ?? [])
			.filter((component) => component.phase === 'homing')
			.map((component) => component.component)
	);
	const commandName = $derived(
		typeof $robotStatus?.current_command?.command === 'string' ? $robotStatus.current_command.command : null
	);
	const isHomeCommand = $derived(commandName === 'home' || commandName === 'recover');

	const needsHomeSource = createToastSource('status');
	const progressSource = createToastSource('status');
	// The last homing failure stays up until the next attempt starts or nothing needs homing,
	// so a red toast never outlives a successful retry.
	const failureSource = createToastSource('error');

	function reportFailure(motor: string, detail: string, code?: string): void {
		const named = t('Homing {motor} failed.', { motor: motorLabel(motor) });
		const reason = detail === '' ? '' : errorText(code, detail);
		failureSource.report(reason === '' ? named : `${named} ${reason}`, { key: `home-failed:${motor}` });
		hasFailed = true;
		resolvingMotors = null;
	}

	// A homing run that starts while the robot needs homing is confirmed once it ends with
	// nothing left to home, whoever started it. A failure anywhere in the run cancels it.
	let resolvingMotors = $state<string[] | null>(null);
	let wasHoming = false;
	let confirmGraceTimer: ReturnType<typeof setTimeout> | null = null;

	function clearConfirmGrace(): void {
		if (confirmGraceTimer !== null) {
			clearTimeout(confirmGraceTimer);
			confirmGraceTimer = null;
		}
	}

	// This toast's own homes go one motor at a time through the debug endpoint: the server
	// rejects concurrent motion with 409. A successful home republishes status without that motor.
	let homingMotor = $state<string | null>(null);
	let queuedMotors = $state<string[]>([]);
	let batchTotal = $state(0);
	let batchDone = $state(0);
	const isQueueBusy = $derived(homingMotor !== null || queuedMotors.length > 0);

	// A home command is queued before it shows up as the current command; hold the prompt back
	// in between so it does not flash.
	let isCommandRequested = $state(false);
	let commandRequestTimer: ReturnType<typeof setTimeout> | null = null;

	// Once a home has failed the bulk action reads retry until the motors are homed.
	let hasFailed = $state(false);

	// Startup homing has its own progress view and no status yet, so only a running robot counts.
	const isRobotHoming = $derived($robotStatus != null && (isHomeCommand || trackerHoming.length > 0));
	const isHoming = $derived(isQueueBusy || isCommandRequested || isRobotHoming);

	const CHERRY_PICKER_LABELS: Record<string, string> = {
		cp_x: 'cherry picker X',
		cp_y: 'cherry picker Y',
		cp_z: 'cherry picker Z',
		cp_tube_gripper: 'cherry picker tube gripper'
	};

	function isCherryPickerMotor(motor: string): boolean {
		return motor in CHERRY_PICKER_LABELS;
	}

	function motorLabel(motor: string): string {
		const cherryPicker = CHERRY_PICKER_LABELS[motor];
		return cherryPicker === undefined ? motor.replace(/_/g, ' ') : t(cherryPicker);
	}

	// Read from the motors' homed flags in memory, so polling puts nothing on the bus. A failed
	// read keeps the last list: a blip must not make the prompt flicker.
	async function refreshCherryPicker(): Promise<void> {
		try {
			const result = await getCherryPickerHoming();
			cherryPickerUnhomed = result.enabled === true ? result.unhomed : [];
		} catch {
			// the robot status stream reports an unreachable API
		}
	}

	// Only while the status stream is live: the API is up and the session signed in, so a poll
	// never sets off a sign-in or a session-expired toast.
	const isStatusLive = $derived($robotStatus != null);
	$effect(() => {
		if (isStatusLive === false) {
			return;
		}
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;
		async function poll(): Promise<void> {
			await refreshCherryPicker();
			if (isActive === true) {
				timer = setTimeout(poll, CHERRY_PICKER_POLL_MS);
			}
		}
		void poll();
		return () => {
			isActive = false;
			if (timer !== null) {
				clearTimeout(timer);
			}
		};
	});

	async function homeOne(motor: string): Promise<{ success: boolean }> {
		if (isCherryPickerMotor(motor) === false) {
			return homeMotor(motor);
		}
		try {
			return await homeCherryPickerMotor(motor as CherryPickerMotorName);
		} finally {
			// the prompt drops the motor now, not at the next poll
			await refreshCherryPicker();
		}
	}

	function progressMessage(): string {
		if (homingMotor !== null) {
			if (batchTotal > 1) {
				return t('Homing {motor} motor ({done} of {total}).', {
					motor: motorLabel(homingMotor),
					done: batchDone + 1,
					total: batchTotal
				});
			}
			return t('Homing {motor} motor.', { motor: motorLabel(homingMotor) });
		}
		if (trackerHoming.length === 1) {
			return t('Homing {motor} motor.', { motor: motorLabel(trackerHoming[0] as string) });
		}
		if (trackerHoming.length > 1) {
			return t('Homing {motors} motors.', { motors: trackerHoming.map(motorLabel).join(', ') });
		}
		if (commandName === 'recover') {
			return t('Recovering the tool.');
		}
		return t('Homing motors.');
	}

	async function didHome(requested: string[]): Promise<void> {
		const fresh = requested.filter((motor) => homingMotor !== motor && queuedMotors.includes(motor) === false);
		if (fresh.length === 0) {
			return;
		}
		queuedMotors = orderForHoming([...queuedMotors, ...fresh]);
		if (homingMotor !== null) {
			batchTotal += fresh.length;
			return;
		}
		batchTotal = queuedMotors.length;
		batchDone = 0;
		failureSource.report('');
		while (queuedMotors.length > 0) {
			const [next, ...rest] = queuedMotors;
			queuedMotors = rest;
			homingMotor = next;
			let failure: string | null = null;
			try {
				const result = await homeOne(next);
				if (result?.success !== true) {
					failure = '';
				}
			} catch (err) {
				failure = err instanceof Error ? err.message : '';
			}
			if (failure !== null) {
				// Stop the queue so the operator sees the failure before more motion. The
				// needs-home toast comes back with whatever is still unhomed.
				reportFailure(next, failure);
				queuedMotors = [];
			} else {
				batchDone += 1;
			}
		}
		homingMotor = null;
		batchTotal = 0;
		batchDone = 0;
	}

	// With no motors named, only a full home clears the flag.
	async function didHomeRobot(): Promise<void> {
		if (isCommandRequested === true) {
			return;
		}
		isCommandRequested = true;
		failureSource.report('');
		// The command shows up as current within a status publish; if it already came and went,
		// stop holding the prompt back after a while.
		commandRequestTimer = setTimeout(() => {
			isCommandRequested = false;
		}, 10000);
		try {
			await homeRobot();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The home command failed.'));
			isCommandRequested = false;
		}
	}

	function toastActions(): ToastAction[] {
		const bulkLabel = hasFailed ? t('retry') : t('home all');

		// The robot needs a full home with no axes named; that home takes the cherry picker too.
		if (robotNeedsHome === true && robotMotors.length === 0) {
			return [{ label: bulkLabel, onClick: () => didHomeRobot() }];
		}

		if (motors.length === 1 && hasFailed) {
			return [{ label: t('retry'), onClick: () => didHome(motors) }];
		}

		const perMotor = motors.map((motor) => ({
			label: t('home {motor}', { motor: motorLabel(motor) }),
			onClick: () => didHome([motor])
		}));

		if (motors.length < 2) {
			return perMotor;
		}

		return [{ label: bulkLabel, onClick: () => didHome(motors) }, ...perMotor];
	}

	$effect(() => {
		if (needsHome === false) {
			queuedMotors = [];
			hasFailed = false;
			failureSource.report('');
		}
	});

	// The request hold ends once the command is running; from then on the current command
	// keeps the prompt back until it is done.
	$effect(() => {
		if (isHomeCommand === true && isCommandRequested === true) {
			isCommandRequested = false;
			if (commandRequestTimer !== null) {
				clearTimeout(commandRequestTimer);
				commandRequestTimer = null;
			}
		}
	});

	// A home command fails on the worker, not in a response, so its failure is read off the
	// init progress stream: a motor that goes from homing to failed while the command runs.
	// The toast's own homes report their failure from the response instead.
	let previousPhases = new Map<string, string>();
	$effect(() => {
		const components = $robotInit?.components ?? [];
		const isCommandHoming = isHomeCommand || isCommandRequested;
		const isOwnHoming = isQueueBusy;
		for (const component of components) {
			const before = previousPhases.get(component.component);
			if (
				component.phase === 'failed' &&
				before === 'homing' &&
				isCommandHoming === true &&
				isOwnHoming === false
			) {
				reportFailure(component.component, component.reason ?? '', component.code ?? undefined);
			}
		}
		previousPhases = new Map(components.map((component) => [component.component, component.phase]));
	});

	// While any homing runs the prompt steps aside for a progress toast; each home republishes
	// status, and the prompt would otherwise pop back with the motors still waiting their turn.
	// Once homing is done it returns only if something is still unhomed. Both stay up until
	// their condition is over. While gripper activation is pending the gripper toast owns the
	// state: its Recover homes the lost axes.
	$effect(() => {
		const shown =
			needsHome === true && isHoming === false && $robotStatus?.gripper_activation_pending !== true;
		needsHomeSource.report(shown ? message : '', {
			key: shown ? `needs-home:${motorsKey}` : '',
			actions: shown ? toastActions() : undefined,
			persistent: true
		});
	});

	$effect(() => {
		if (isHoming === true && wasHoming === false) {
			clearConfirmGrace();
			resolvingMotors = needsHome === true ? motors : null;
		}
		wasHoming = isHoming;
	});

	// The last home clears the flag in a status publish that can land just after the homing
	// phase ends, so a run that ends with the flag still up gets a moment before it counts
	// as unresolved.
	$effect(() => {
		if (isHoming === true || resolvingMotors === null) {
			return;
		}
		if (needsHome === false) {
			clearConfirmGrace();
			const only = resolvingMotors.length === 1 ? resolvingMotors[0] : undefined;
			postToast(
				'status',
				only === undefined ? t('Motors homed.') : t('{motor} motor homed.', { motor: motorLabel(only) })
			);
			resolvingMotors = null;
			return;
		}
		if (confirmGraceTimer === null) {
			confirmGraceTimer = setTimeout(() => {
				confirmGraceTimer = null;
				resolvingMotors = null;
			}, 2000);
		}
	});

	$effect(() => {
		const text = isHoming === true ? progressMessage() : '';
		progressSource.report(text, { key: isHoming === true ? 'homing-progress' : '', persistent: true });
	});

	$effect(() => () => {
		needsHomeSource.release();
		progressSource.release();
		failureSource.release();
		if (commandRequestTimer !== null) {
			clearTimeout(commandRequestTimer);
		}
		clearConfirmGrace();
	});
</script>

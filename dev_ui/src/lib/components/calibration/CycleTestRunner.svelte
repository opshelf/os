<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		abortCycleTest,
		continueCycleTest,
		getCycleTest,
		startCycleTest,
		type CycleTestConfig,
		type CycleTestMode,
		type CycleTestMotor,
		type CycleTestSnapshot
	} from '$lib/api';
	import { createReconnectingEventSource, type ReconnectingEventSource } from '$lib/sse';
	import { postToast } from '$lib/toasts';
	import { errorText, t } from '$lib/i18n.svelte';

	const CONFIG_STORAGE_KEY = 'opshelf.calibration.cycle-test.config';
	const MODES: { value: CycleTestMode; label: string }[] = [
		{ value: 'retrieve_store', label: 'retrieve → store' },
		{ value: 'store_retrieve', label: 'store → retrieve' },
		{ value: 'store_only', label: 'store only' },
		{ value: 'retrieve_only', label: 'retrieve only' },
		{ value: 'quick', label: 'quick pick/place' },
		{ value: 'motion', label: 'motion: X, Y, rotate, door' }
	];

	const MOTORS: { value: CycleTestMotor; label: string }[] = [
		{ value: 'x_axis', label: 'X' },
		{ value: 'y_axis', label: 'Y' },
		{ value: 'rotate', label: 'rotate' },
		{ value: 'door', label: 'door' }
	];

	let mode = $state<CycleTestMode>('retrieve_store');
	let target = $state<string>('');
	let start = $state<string>('');
	let skip = $state<string>('');
	let shuffle = $state<boolean>(false);
	let step = $state<boolean>(false);
	let motors = $state<CycleTestMotor[]>(MOTORS.map((item) => item.value));
	let loop = $state<'once' | 'forever' | 'count'>('once');
	let loopCount = $state<number | null>(2);

	let snapshot = $state<CycleTestSnapshot | null>(null);
	let stream: ReconnectingEventSource | null = null;
	let isRequesting = $state<boolean>(false);
	let receivedAt = $state<number>(0);
	let now = $state<number>(0);
	let clock: ReturnType<typeof setInterval> | null = null;

	const isActive = $derived(snapshot?.state === 'running' || snapshot?.state === 'paused');
	// The motion test moves motors, not cells, so the cell fields do not apply to it.
	const isMotion = $derived(mode === 'motion');
	const passedCount = $derived(snapshot?.results.filter((result) => result.passed).length ?? 0);
	const doneCount = $derived(
		snapshot?.results.filter((result) => result.cell !== snapshot?.current).length ?? 0
	);
	// No snapshot arrives while a robot command runs, so the elapsed time ticks locally from the last one.
	const elapsedS = $derived(
		snapshot === null ? 0 : snapshot.elapsed_s + (isActive ? Math.max(0, now - receivedAt) / 1000 : 0)
	);
	const failedResult = $derived(snapshot?.results.find((result) => result.passed === false && result.cell !== snapshot?.current) ?? null);

	onMount(function () {
		if (browser === false) {
			return;
		}

		restoreConfig();
		void didLoad();

		return function () {
			closeStream();
			stopClock();
		};
	});

	async function didLoad(): Promise<void> {
		try {
			applySnapshot(await getCycleTest());
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to load cycle test state.'));
		}
	}

	function applySnapshot(next: CycleTestSnapshot): void {
		const wasActive = snapshot?.state === 'running' || snapshot?.state === 'paused';

		snapshot = next;
		receivedAt = Date.now();
		now = receivedAt;

		if (wasActive === true && next.state === 'failed') {
			postToast('error', describeFailure(next));
		}

		if (next.state === 'running' || next.state === 'paused') {
			openStream();
			startClock();
		} else {
			closeStream();
			stopClock();
		}
	}

	function startClock(): void {
		if (clock !== null) {
			return;
		}

		clock = setInterval(function () {
			now = Date.now();
		}, 1000);
	}

	function stopClock(): void {
		if (clock !== null) {
			clearInterval(clock);
		}

		clock = null;
	}

	function formatDuration(seconds: number): string {
		const total = Math.floor(seconds);
		const hours = Math.floor(total / 3600);
		const minutes = Math.floor((total % 3600) / 60);
		const rest = String(total % 60).padStart(2, '0');

		return hours > 0 ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
	}

	function describeFailure(run: CycleTestSnapshot): string {
		const fault = run.hardware_fault ?? run.error;

		if (fault !== null) {
			return errorText(run.code ?? undefined, fault);
		}

		const result = run.results.find((item) => item.passed === false);

		if (result === undefined || result.error === null) {
			return t('The cycle test failed.');
		}

		return t('Failed at {cell}: {error}.', { cell: result.cell, error: errorText(result.code ?? undefined, result.error).replace(/[.。]+$/, '') });
	}

	// Indexes on these devices are single digits, so "b32" becomes "B:3:2" as it is typed.
	function formatCellInput(value: string): string {
		return value
			.toUpperCase()
			.replace(/[^FB0-9,:]/g, '')
			.split(',')
			.map((part) => part.replace(/:/g, '').split('').join(':'))
			.join(',');
	}

	function didInputCell(event: Event, assign: (value: string) => void): void {
		const input = event.target as HTMLInputElement;
		const formatted = formatCellInput(input.value);

		input.value = formatted;
		assign(formatted);
	}

	function openStream(): void {
		if (stream !== null) {
			return;
		}

		stream = createReconnectingEventSource({
			path: '/calibration/cycle-test/stream',
			events: {
				snapshot: (event) => applySnapshot(JSON.parse((event as MessageEvent<string>).data))
			}
		});
		stream.connect();
	}

	function closeStream(): void {
		stream?.close();
		stream = null;
	}

	function buildConfig(): CycleTestConfig {
		return {
			mode,
			target: isMotion ? null : target.trim() || null,
			start: isMotion ? null : start.trim() || null,
			skip: isMotion ? null : skip.trim() || null,
			shuffle: isMotion ? false : shuffle,
			loop: loop === 'once' ? null : loop === 'forever' ? 0 : Math.max(1, Number(loopCount) || 1),
			step,
			motors: isMotion ? motors : undefined
		};
	}

	function persistConfig(): void {
		try {
			window.localStorage.setItem(
				CONFIG_STORAGE_KEY,
				JSON.stringify({ mode, target, start, skip, shuffle, step, loop, loopCount, motors })
			);
		} catch {
			return;
		}
	}

	function restoreConfig(): void {
		try {
			const stored = JSON.parse(window.localStorage.getItem(CONFIG_STORAGE_KEY) ?? 'null');

			if (stored === null || typeof stored !== 'object') {
				return;
			}

			mode = MODES.some((item) => item.value === stored.mode) ? stored.mode : mode;
			target = typeof stored.target === 'string' ? stored.target : target;
			start = typeof stored.start === 'string' ? stored.start : start;
			skip = typeof stored.skip === 'string' ? stored.skip : skip;
			shuffle = stored.shuffle === true;
			step = stored.step === true;

			// A config saved before motors could be chosen has no list: keep them all selected.
			if (Array.isArray(stored.motors)) {
				motors = MOTORS.map((item) => item.value).filter((value) => stored.motors.includes(value));
			}

			loop = ['once', 'forever', 'count'].includes(stored.loop) ? stored.loop : loop;
			loopCount = typeof stored.loopCount === 'number' ? stored.loopCount : loopCount;
		} catch {
			return;
		}
	}

	async function request(action: () => Promise<CycleTestSnapshot>, fallback: string): Promise<void> {
		isRequesting = true;

		try {
			applySnapshot(await action());
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : fallback);
		} finally {
			isRequesting = false;
		}
	}

	// Server-side 422s are scrubbed to a generic sentence, so name the bad field here.
	const FIELD_PATTERNS: [string, () => string, RegExp][] = [
		['target', () => target, /^([FB]|\d+|[FB]:\d+|\d+:\d+|[FB]:\d+:\d+)$/i],
		['start cell', () => start, /^[FB]:\d+:\d+$/i],
		['skip', () => skip, /^[FB]:\d+(:\d+)?(\s*,\s*[FB]:\d+(:\d+)?)*$/i]
	];

	function invalidField(): string | null {
		if (isMotion) {
			return null;
		}

		for (const [name, read, pattern] of FIELD_PATTERNS) {
			const value = read().trim();

			if (value !== '' && pattern.test(value) === false) {
				return name;
			}
		}

		return null;
	}

	async function didClickStart(): Promise<void> {
		if (isMotion && motors.length === 0) {
			postToast('error', t('Select at least one motor to cycle.'));
			return;
		}

		const field = invalidField();

		if (field !== null) {
			postToast(
				'error',
				t('Enter the {field} in the format the placeholder shows.', { field: t(field) })
			);
			return;
		}

		persistConfig();
		await request(() => startCycleTest(buildConfig()), t('Failed to start the cycle test.'));
	}

	function didClickContinue(): Promise<void> {
		return request(continueCycleTest, t('Failed to continue the cycle test.'));
	}

	function didClickAbort(): Promise<void> {
		return request(abortCycleTest, t('Failed to abort the cycle test.'));
	}

</script>

<div class="scroll-x cycle-test">
	<table>
		<thead>
			<tr>
				<th colspan="3">{t('cycle test')}</th>
			</tr>
		</thead>
		<tbody>
			<tr>
				<td>
					<span class="field-label">{t('mode')}</span>
					<select bind:value={mode} disabled={isActive}>
						{#each MODES as item}
							<option value={item.value}>{t(item.label)}</option>
						{/each}
					</select>
				</td>
				<td colspan="2">
					<span class="field-label">{t('loop')}</span>
					<div class="inline">
						<select bind:value={loop} disabled={isActive}>
							<option value="once">{t('once')}</option>
							<option value="count">{t('times')}</option>
							<option value="forever">{t('until abort')}</option>
						</select>
						{#if loop === 'count'}
							<input type="number" min="1" class="short" bind:value={loopCount} disabled={isActive} />
						{/if}
					</div>
				</td>
			</tr>
			<tr>
				<td>
					<span class="field-label">{t('target')}</span>
					<input
						type="text"
						placeholder="F, 2, F:2, 2:3, F:2:3"
						value={target}
						oninput={(event) => didInputCell(event, (value) => (target = value))}
						disabled={isActive || isMotion}
					/>
				</td>
				<td>
					<span class="field-label">{t('start cell')}</span>
					<input
						type="text"
						class="cell-input"
						placeholder="B:0:3"
						value={start}
						oninput={(event) => didInputCell(event, (value) => (start = value))}
						disabled={isActive || isMotion}
					/>
				</td>
				<td>
					<span class="field-label">{t('skip')}</span>
					<input
						type="text"
						class="cell-input"
						placeholder="F:1"
						value={skip}
						oninput={(event) => didInputCell(event, (value) => (skip = value))}
						disabled={isActive || isMotion}
					/>
				</td>
			</tr>
			<tr>
				<td colspan="3">
					<label class="toggle"><input type="checkbox" bind:checked={shuffle} disabled={isActive || isMotion} /><span>{t('shuffle')}</span></label>
				</td>
			</tr>
			<tr>
				<td colspan="3">
					<label class="toggle"><input type="checkbox" bind:checked={step} disabled={isActive} /><span>{isMotion ? t('pause after each move') : t('pause after each cell')}</span></label>
				</td>
			</tr>
			{#if isMotion}
				<tr>
					<td colspan="3">
						<span class="field-label">{t('motors to cycle')}</span>
						<div class="inline">
							{#each MOTORS as item (item.value)}
								<label class="toggle"><input type="checkbox" value={item.value} bind:group={motors} disabled={isActive} /><span>{t(item.label)}</span></label>
							{/each}
						</div>
					</td>
				</tr>
				<tr>
					<td colspan="3">{t('Each cycle moves every selected motor once, alternating ends. Home the robot and retract the stage and Z first.')}</td>
				</tr>
			{/if}
			<tr>
				<td colspan="3">
					<div class="inline">
						<button type="button" onclick={didClickStart} disabled={isActive || isRequesting}>{t('start')}</button>
						<button
							type="button"
							onclick={didClickContinue}
							disabled={snapshot?.state !== 'paused' || isRequesting}
						>
							{t('continue')}
						</button>
						<button type="button" onclick={didClickAbort} disabled={isActive === false || snapshot?.aborting === true || isRequesting}>
							{t('abort')}
						</button>
					</div>
				</td>
			</tr>
		</tbody>
	</table>
</div>

{#if snapshot !== null && snapshot.run_id !== null}
	<div class="scroll-x cycle-test">
		<table>
			<thead>
				<tr>
					<th colspan="2">{t('test progress')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<td>{t('state')}</td>
					<td>{snapshot.state}{snapshot.current !== null ? ` ${snapshot.current}` : ''}</td>
				</tr>
				{#if snapshot.config?.loop !== null && snapshot.config?.loop !== undefined}
					<tr>
						<td>{t('loop')}</td>
						<td>{snapshot.config.loop > 0 ? t('{loop} of {total}', { loop: snapshot.loop, total: snapshot.config.loop }) : snapshot.loop}</td>
					</tr>
				{/if}
				<tr>
					<td>{t('passed')}</td>
					<td>{passedCount}</td>
				</tr>
				{#if snapshot.total > 0}
					<tr>
						<td>{t('remaining')}</td>
						<td>{snapshot.total - doneCount}</td>
					</tr>
				{/if}
				<tr>
					<td>{t('loops completed')}</td>
					<td>{snapshot.loops_passed}</td>
				</tr>
				<tr>
					<td>{t('cycles completed')}</td>
					<td>{snapshot.cycles}</td>
				</tr>
				<tr>
					<td>{t('failures')}</td>
					<td class:fail={snapshot.failures > 0}>{snapshot.failures}</td>
				</tr>
				<tr>
					<td>{t('elapsed')}</td>
					<td>{formatDuration(elapsedS)}</td>
				</tr>
				{#if snapshot.cycle_avg_s !== null}
					<tr>
						<td>{t('avg cycle')}</td>
						<td>{snapshot.cycle_avg_s.toFixed(1)} s</td>
					</tr>
				{/if}
				{#if failedResult !== null}
					<tr>
						<td>{t('failed')}</td>
						<td class="fail">{failedResult.cell}{failedResult.error !== null ? `: ${errorText(failedResult.code ?? undefined, failedResult.error)}` : ''}</td>
					</tr>
				{/if}
				{#if snapshot.hardware_fault !== null}
					<tr>
						<td>{t('hardware fault')}</td>
						<td class="fail">{errorText(snapshot.code ?? undefined, snapshot.hardware_fault)}</td>
					</tr>
				{:else if snapshot.error !== null}
					<tr>
						<td>{t('error')}</td>
						<td class="fail">{errorText(snapshot.code ?? undefined, snapshot.error)}</td>
					</tr>
				{/if}
			</tbody>
		</table>
	</div>
{/if}

<style>
	.cycle-test {
		margin-top: 1.5em;
	}

	.field-label {
		display: block;
		margin-bottom: 0.25rem;
	}

	.inline {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 0.75rem;
	}

	.toggle {
		display: flex;
		align-items: center;
		gap: 0.5rem;
	}

	.short {
		width: 5em;
	}

	.cell-input {
		width: 6ch;
	}

	.fail {
		color: #c62828;
	}
</style>

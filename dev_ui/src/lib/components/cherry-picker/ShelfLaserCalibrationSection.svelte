<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		abortLaserAutoCalibration,
		buildLaserAutoCalibrationStreamUrl,
		formatLaserFailure,
		getCherryPickerShelfAssignment,
		getLaserAutoCalibrationStatus,
		getLaserAutoCalibrationStreamError,
		normalizeLaserAutoCalibrationSnapshot,
		type CherryPickerShelfAssignment,
		type LaserAutoCalibrationRequest,
		type LaserAutoCalibrationSnapshot
	} from '$lib/api';
	import { developerPin, ensureValidToken, isAuthenticated, loginAsDeveloper } from '$lib/auth';
	import { t } from '$lib/i18n.svelte';
	import { sideIndex } from '$lib/side';
	import { createReconnectingEventSource, type ReconnectingEventSource } from '$lib/sse';
	import { postToast } from '$lib/toasts';

	// The laser calibration of the cherry picker's shelf. A front side or module run leaves that
	// shelf as it is, since it normally stands empty and the laser finds a cell only by the bin
	// in it; this runs the single-shelf calibration on it once the operator has filled it.
	let { oncompleted }: { oncompleted?: () => void } = $props();

	let assignment = $state<CherryPickerShelfAssignment | null>(null);
	let snapshot = $state<LaserAutoCalibrationSnapshot | null>(null);
	let stream: ReconnectingEventSource | null = null;
	let isStarting = $state(false);
	let isAborting = $state(false);
	let message = $state('');

	const shelfIdx = $derived(assignment?.enabled === true ? assignment.shelf_idx : null);
	const isRunning = $derived(
		snapshot !== null && (snapshot.state === 'starting' || snapshot.state === 'running' || snapshot.state === 'applying')
	);

	function request(shelf: number): LaserAutoCalibrationRequest {
		return { mode: 'shelf', side: 'front_module', shelf_idx: shelf };
	}

	function isThisShelf(scope: LaserAutoCalibrationRequest | undefined, shelf: number | null): boolean {
		return (
			scope !== undefined &&
			shelf !== null &&
			scope.mode === 'shelf' &&
			sideIndex(scope.side) === sideIndex('front_module') &&
			scope.shelf_idx === shelf
		);
	}

	async function load(): Promise<void> {
		try {
			assignment = await getCherryPickerShelfAssignment();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the cherry picker shelf.'));
			return;
		}
		// Rejoin a calibration of this shelf already running, e.g. after a reload.
		try {
			const status = await getLaserAutoCalibrationStatus();
			if (isThisShelf(status.requested_scope, shelfIdx) === true) {
				snapshot = status;
				if (isRunning === true) {
					connect();
				}
			}
		} catch {
			// Nothing to rejoin.
		}
	}

	function close(): void {
		stream?.close();
		stream = null;
	}

	function connect(): void {
		const shelf = shelfIdx;
		if (shelf === null) {
			return;
		}
		close();
		// Subscribe only: a dropped connection never starts a second run.
		const next = createReconnectingEventSource({
			path: () => buildLaserAutoCalibrationStreamUrl(request(shelf), { subscribeOnly: true }),
			onError: didLoseStream,
			events: { snapshot: didReceiveSnapshot }
		});
		stream = next;
		next.connect();
	}

	function didReceiveSnapshot(event: Event): void {
		if (event instanceof MessageEvent === false) {
			return;
		}
		try {
			snapshot = normalizeLaserAutoCalibrationSnapshot(JSON.parse(event.data));
		} catch {
			return;
		}
		if (snapshot.state === 'completed') {
			message = t('The cherry picker shelf is calibrated. Take the bins out of its cells.');
			close();
			oncompleted?.();
		} else if (snapshot.state === 'cancelled') {
			message = t('Laser auto calibration cancelled.');
			close();
		} else if (snapshot.state === 'failed') {
			message = '';
			postToast('error', formatLaserFailure(snapshot));
			close();
		}
	}

	async function didLoseStream(): Promise<void> {
		if (isRunning === true) {
			return; // the stream reconnects on its own
		}
		const shelf = shelfIdx;
		close();
		// A finished run has reported itself; otherwise ask the server why the stream closed.
		if (snapshot === null && shelf !== null) {
			const error = await getLaserAutoCalibrationStreamError(request(shelf), { subscribeOnly: true });
			if (error !== null) {
				postToast('error', error.message);
			}
		}
	}

	async function refreshStreamAuthentication(): Promise<void> {
		if (developerPin() === null) {
			return;
		}
		try {
			if (isAuthenticated() === true) {
				await ensureValidToken();
			} else {
				await loginAsDeveloper();
			}
		} catch {
			try {
				await loginAsDeveloper();
			} catch {
				// The start request reports the rejection.
			}
		}
	}

	async function didClickStart(): Promise<void> {
		if (isStarting === true || isRunning === true) {
			return;
		}
		// The assignment may have changed since this section read it: calibrate the shelf
		// assigned now, never a shelf that has gone back to storage.
		try {
			assignment = await getCherryPickerShelfAssignment();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the cherry picker shelf.'));
			return;
		}
		const shelf = shelfIdx;
		if (shelf === null) {
			return;
		}
		const confirmed = confirm(
			t(
				'Put a bin in every cell of front shelf {shelf}: the laser finds a cell only by the bin in it. The cherry picker homes and stays still until the calibration ends. Start?',
				{ shelf }
			)
		);
		if (confirmed !== true) {
			return;
		}
		isStarting = true;
		message = '';
		try {
			await refreshStreamAuthentication();
			// The only request that may start motion.
			const startError = await getLaserAutoCalibrationStreamError(request(shelf), { reportNetworkFailure: true });
			if (startError !== null) {
				// A lost response (status 0) may still have started the run: rejoin it if so.
				const status = startError.status === 0 ? await getLaserAutoCalibrationStatus().catch(() => null) : null;
				if (status === null || isThisShelf(status.requested_scope, shelf) === false) {
					postToast('error', startError.message);
					return;
				}
				snapshot = status;
			} else {
				snapshot = await getLaserAutoCalibrationStatus().catch(() => snapshot);
			}
			message = t('Auto calibration started.');
			connect();
		} finally {
			isStarting = false;
		}
	}

	async function didClickAbort(): Promise<void> {
		isAborting = true;
		try {
			snapshot = await abortLaserAutoCalibration();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to abort auto calibration.'));
		} finally {
			isAborting = false;
		}
	}

	onMount(() => {
		void load();
	});

	onDestroy(close);

	// a server state or stage name ("fine-scan") as table text ("Fine scan")
	function sentenceCase(value: string): string {
		const text = value.replace(/[-_]+/g, ' ');
		return text.charAt(0).toUpperCase() + text.slice(1);
	}
</script>

<h3 class="heading">{t('Shelf laser calibration')}</h3>

{#if assignment === null || assignment.enabled === false}
	<!-- the shelf assignment above says why -->
{:else if shelfIdx === null}
	<p>{t('Assign a shelf to the cherry picker first.')}</p>
{:else}
	<p class="hint">
		{t(
			'Laser auto calibration of the front side leaves the cherry picker shelf as it is, because it normally stands empty. Calibrate it here instead.'
		)}
		{t('Put a bin in every cell of the shelf before you start, and take them out when it completes.')}
		{t(
			'A shelf the grid does not have yet cannot be calibrated here: clear the assignment, put a bin in every cell of that shelf, run the laser calibration of the front side, then assign it.'
		)}
	</p>
	<div class="scroll-x">
		<table>
			<tbody>
				<tr>
					<td>{t('Front shelf')}</td>
					<td>{shelfIdx}</td>
				</tr>
				{#if snapshot !== null && isThisShelf(snapshot.requested_scope, shelfIdx)}
					<tr>
						<td>{t('State')}</td>
						<td>{sentenceCase(snapshot.state)}</td>
					</tr>
					<tr>
						<td>{t('Current stage')}</td>
						<td>{snapshot.current_stage === null ? '-' : sentenceCase(snapshot.current_stage)}</td>
					</tr>
					<tr>
						<td>{t('Detected cells')}</td>
						<td>{snapshot.front_detected_cell_count}</td>
					</tr>
				{/if}
			</tbody>
		</table>
	</div>
	{#if message !== ''}
		<p>{message}</p>
	{/if}
	<div class="buttons">
		<button type="button" onclick={didClickStart} disabled={isStarting || isRunning}>{t('Calibrate Shelf')}</button>
		<button type="button" onclick={didClickAbort} disabled={isRunning === false || isAborting}>{t('Abort')}</button>
	</div>
{/if}

<style>
	.heading {
		margin-top: 2em;
	}

	.hint {
		margin-top: 0;
	}

	.buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.75em;
		margin: 0.5em 0 1.5em;
	}
</style>

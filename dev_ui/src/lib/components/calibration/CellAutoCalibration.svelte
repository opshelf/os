<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		abortLaserAutoCalibration,
		buildLaserAutoCalibrationStreamUrl,
		calibrateGripperOpenPosition,
		decideLaserAutoCalibration,
		getLaserAutoCalibrationStatus,
		getLaserAutoCalibrationStreamError,
		getLaserZStallEnabled,
		getStorageGrid,
		saveLaserZStallEnabled,
		type GripperOpenPositionResult,
		type LaserAutoCalibrationDecision,
		type LaserAutoCalibrationRequest,
		type LaserAutoCalibrationSideChangeReport,
		type LaserAutoCalibrationSnapshot,
		type StorageGrid
	} from '$lib/api';
	import { formatLaserFailure, normalizeLaserAutoCalibrationSnapshot } from '$lib/api';
	import { activeVocabulary, activeVocabularyStore, sideIndex, sideLabel } from '$lib/side';
	import { createReconnectingEventSource, type ReconnectingEventSource } from '$lib/sse';
	import { developerPin, ensureValidToken, isAuthenticated, loginAsDeveloper } from '$lib/auth';
	import { postToast } from '$lib/toasts';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { t } from '$lib/i18n.svelte';

	let vocabulary = $state(activeVocabulary());
	$effect(() => activeVocabularyStore.subscribe((v) => {
		vocabulary = v;
	}));

	let snapshot = $state<LaserAutoCalibrationSnapshot | null>(null);
	let storageGrid = $state<StorageGrid | null>(null);
	let error = $state<string>('');
	let message = $state<string>('');
	let isLoading = $state<boolean>(true);
	let isConnecting = $state<boolean>(false);
	let isStreamOpen = $state<boolean>(false);
	let isAborting = $state<boolean>(false);
	let isDeciding = $state<boolean>(false);
	let isAllSelected = $state<boolean>(true);
	let isGripperCalibrationSelected = $state<boolean>(false);
	let isMeasuringGripper = $state<boolean>(false);
	// A measure-now result is newer than the run snapshot's until the next run starts.
	let measuredGripperResult = $state<GripperOpenPositionResult | null>(null);
	let isZStallEnabled = $state<boolean>(false);
	let isSavingZStall = $state<boolean>(false);
	let selectedSide = $state<'' | 'front_module' | 'back_module'>('');
	let selectedShelf = $state<string>('');
	let selectedCell = $state<string>('');
	let activeRequestedScope = $state<LaserAutoCalibrationRequest | null>(null);
	let stream = $state<ReconnectingEventSource | null>(null);

	const isSessionActive = $derived.by(() => {
		if (snapshot === null) {
			return false;
		}

		return (
			snapshot.state === 'starting' || snapshot.state === 'running' || snapshot.state === 'applying'
		);
	});

	const isStreamReconnecting = $derived.by(() => {
		if (snapshot === null) {
			return false;
		}

		if (stream === null) {
			return false;
		}

		return shouldAutoConnect(snapshot) === true && isStreamOpen === false && isConnecting === false;
	});

	// A held result is dropped by the next run, so nothing may start until it is decided.
	const isDecisionPending = $derived(snapshot?.state === 'awaiting_decision');
	const changeReport = $derived(snapshot?.change_report ?? null);
	const reportSides = $derived.by(() => {
		const bySide: [LaserAutoCalibrationSideChangeReport | null, LaserAutoCalibrationSideChangeReport | null] = [
			null,
			null
		];
		for (const report of changeReport?.sides ?? []) {
			const side = sideIndex(report.side);
			if (side !== null) {
				bySide[side] = report;
			}
		}
		return bySide;
	});

	const isSelectionDisabled = $derived.by(() => {
		return (
			isDecisionPending === true ||
			isDeciding === true ||
			isSessionActive === true ||
			isConnecting === true ||
			isStreamOpen === true ||
			isStreamReconnecting === true
		);
	});

	const isGripperCalibrationDisabled = $derived.by(() => {
		return selectedShelf !== '' || isSelectionDisabled === true;
	});

	const gripperResult = $derived(measuredGripperResult ?? snapshot?.gripper_open_position ?? null);
	const shelvesWithoutCandidates = $derived.by(() => {
		const bySide: [number[], number[]] = [[], []];
		for (const edge of snapshot?.shelf_edges ?? []) {
			const side = sideIndex(edge.side);
			if (edge.candidate_count === 0 && side !== null) {
				bySide[side].push(edge.y_mm);
			}
		}
		return bySide;
	});

	const isStartDisabled = $derived.by(() => {
		if (isConnecting === true || isStreamOpen === true || isStreamReconnecting === true) {
			return true;
		}

		if (isDecisionPending === true || isDeciding === true) {
			return true;
		}

		if (isAllSelected === true) {
			return false;
		}

		return false;
	});

	const defaultRequestedScope: LaserAutoCalibrationRequest = { mode: 'all' };

	onMount(function () {
		if (browser === false) {
			return;
		}

		void didLoad();

		return function () {
			didCloseStream();
		};
	});

	async function didLoad(): Promise<void> {
		isLoading = true;
		error = '';

		try {
			const [nextSnapshot, nextStorageGrid, nextZStallEnabled] = await Promise.all([
				getLaserAutoCalibrationStatus(),
				getStorageGrid(),
				getLaserZStallEnabled()
			]);

			snapshot = nextSnapshot;
			isZStallEnabled = nextZStallEnabled;

			if (nextSnapshot.requested_scope !== undefined) {
				activeRequestedScope = nextSnapshot.requested_scope;
			}

			storageGrid = nextStorageGrid;
			syncScopeSelection(getSnapshotRequestedScope(nextSnapshot));

			if (shouldAutoConnect(nextSnapshot) === true) {
				didConnectStream();
			}
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to load auto calibration status.');
		} finally {
			isLoading = false;
		}
	}

	function shouldAutoConnect(currentSnapshot: LaserAutoCalibrationSnapshot): boolean {
		return (
			currentSnapshot.state === 'starting' ||
			currentSnapshot.state === 'running' ||
			currentSnapshot.state === 'applying'
		);
	}

	function isTerminalSnapshot(currentSnapshot: LaserAutoCalibrationSnapshot | null): boolean {
		if (currentSnapshot === null) {
			return false;
		}

		return (
			currentSnapshot.state === 'completed' ||
			currentSnapshot.state === 'cancelled' ||
			currentSnapshot.state === 'failed' ||
			currentSnapshot.state === 'awaiting_decision'
		);
	}

	function getSnapshotRequestedScope(
		currentSnapshot: LaserAutoCalibrationSnapshot | null
	): LaserAutoCalibrationRequest {
		if (currentSnapshot?.requested_scope !== undefined) {
			return currentSnapshot.requested_scope;
		}

		if (activeRequestedScope !== null) {
			return activeRequestedScope;
		}

		if (currentSnapshot?.requested_scope === undefined) {
			return defaultRequestedScope;
		}

		return defaultRequestedScope;
	}

	function getShelvesForSide(side: '' | 'front_module' | 'back_module') {
		if (storageGrid === null || side === '') {
			return [];
		}

		if (side === 'front_module') {
			return storageGrid.front_module;
		}

		return storageGrid.back_module;
	}

	function getShelves() {
		return getShelvesForSide(selectedSide);
	}

	function getSelectedShelf() {
		const shelves = getShelves();

		return shelves.find((shelf) => String(shelf.shelf_idx) === selectedShelf) ?? null;
	}

	function getCells() {
		const currentShelf = getSelectedShelf();

		if (currentShelf === null) {
			return [];
		}

		return currentShelf.cells;
	}

	function syncSelection(preferredShelf?: string, preferredCell?: string): void {
		const shelves = getShelvesForSide(selectedSide);

		if (shelves.length === 0) {
			selectedShelf = '';
			selectedCell = '';
			return;
		}

		if (preferredShelf === undefined || preferredShelf === '') {
			selectedShelf = '';
			selectedCell = '';
			return;
		}

		const matchingShelf = shelves.find((shelf) => String(shelf.shelf_idx) === preferredShelf);

		if (matchingShelf === undefined) {
			selectedShelf = '';
			selectedCell = '';
			return;
		}

		selectedShelf = String(matchingShelf.shelf_idx);

		if (preferredCell === undefined || preferredCell === '') {
			selectedCell = '';
			return;
		}

		const matchingCell = matchingShelf.cells.find(
			(cell) => String(cell.cell_idx) === preferredCell
		);

		if (matchingCell === undefined) {
			selectedCell = '';
			return;
		}

		selectedCell = String(matchingCell.cell_idx);
	}

	function syncScopeSelection(requestedScope: LaserAutoCalibrationRequest): void {
		isGripperCalibrationSelected = requestedScope.include_gripper_calibration === true;

		if (requestedScope.mode === 'all') {
			isAllSelected = true;
			selectedSide = '';
			selectedShelf = '';
			selectedCell = '';
			return;
		}

		isAllSelected = false;

		if (requestedScope.mode === 'both') {
			selectedSide = '';
			selectedShelf = '';
			selectedCell = '';
			return;
		}

		if (requestedScope.side !== undefined && sideIndex(requestedScope.side) !== null) {
			selectedSide = sideIndex(requestedScope.side) === 1 ? 'back_module' : 'front_module';
		}

		const nextShelf =
			requestedScope.shelf_idx === undefined ? '' : String(requestedScope.shelf_idx);
		const nextCell = requestedScope.cell_idx === undefined ? '' : String(requestedScope.cell_idx);

		syncSelection(nextShelf, nextCell);

		if (requestedScope.mode === 'shelf' || requestedScope.mode === 'cell') {
			isGripperCalibrationSelected = false;
		}
	}

	// The gripper open position is only measured by all-, both- and side-scoped runs.
	function clearGripperForShelfOrCellScope(): void {
		if (selectedShelf !== '' || selectedCell !== '') {
			isGripperCalibrationSelected = false;
		}
	}

	function getRequestedScope(): LaserAutoCalibrationRequest {
		if (isAllSelected === true) {
			return {
				mode: 'all',
				include_gripper_calibration: isGripperCalibrationSelected
			};
		}

		if (selectedSide === '') {
			return {
				mode: 'both',
				include_gripper_calibration: isGripperCalibrationSelected
			};
		}

		if (selectedShelf === '') {
			return {
				mode: 'side',
				side: selectedSide,
				include_gripper_calibration: isGripperCalibrationSelected
			};
		}

		if (selectedCell === '') {
			return {
				mode: 'shelf',
				side: selectedSide,
				shelf_idx: Number(selectedShelf)
			};
		}

		return {
			mode: 'cell',
			side: selectedSide,
			shelf_idx: Number(selectedShelf),
			cell_idx: Number(selectedCell)
		};
	}

	function didCloseStream(): void {
		if (stream === null) {
			return;
		}

		stream.close();
		stream = null;
		isStreamOpen = false;
		isConnecting = false;
	}

	function didOpenStream(): void {
		isConnecting = false;
		isStreamOpen = true;
		error = '';
		message = t('Auto calibration started.');
	}

	function didReceiveSnapshot(event: Event): void {
		if (event instanceof MessageEvent === false) {
			return;
		}

		try {
			snapshot = normalizeLaserAutoCalibrationSnapshot(JSON.parse(event.data));

			if (snapshot !== null) {
				if (snapshot.requested_scope !== undefined) {
					activeRequestedScope = snapshot.requested_scope;
				}

				syncScopeSelection(getSnapshotRequestedScope(snapshot));
			}

			error = '';

			if (snapshot.state === 'completed') {
				message = t('Laser auto calibration completed.');
				didCloseStream();
				void refreshStorageGrid();
				return;
			}

			if (snapshot.state === 'awaiting_decision') {
				message = '';
				didCloseStream();
				return;
			}

			if (snapshot.state === 'cancelled') {
				message = t('Laser auto calibration cancelled.');
				didCloseStream();
				return;
			}

			if (snapshot.state === 'failed') {
				message = '';
				error = formatLaserFailure(snapshot);
				didCloseStream();
			}
		} catch {
			error = t('Failed to parse laser auto calibration event.');
		}
	}

	async function didReceiveStreamError(): Promise<void> {
		isConnecting = false;
		isStreamOpen = false;

		if (isTerminalSnapshot(snapshot) === true) {
			didCloseStream();
			return;
		}

		if (snapshot === null || shouldAutoConnect(snapshot) === false) {
			const request = activeRequestedScope ?? getRequestedScope();

			didCloseStream();

			const streamError = await getLaserAutoCalibrationStreamError(request, {
				subscribeOnly: true
			});
			error = streamError?.message ?? t('Laser auto calibration stream disconnected.');
			message = '';
			return;
		}

		error = '';
		message = t('Laser auto calibration stream reconnecting.');
	}

	function didChangeAll(event: Event): void {
		const target = event.target as HTMLInputElement;

		isAllSelected = target.checked;

		if (isAllSelected === true) {
			selectedSide = '';
			selectedShelf = '';
			selectedCell = '';
		}

		clearGripperForShelfOrCellScope();

		error = '';
		message = '';
	}

	function didChangeSide(event: Event): void {
		const target = event.target as HTMLSelectElement;

		selectedSide = target.value as '' | 'front_module' | 'back_module';
		syncSelection();
		clearGripperForShelfOrCellScope();
		error = '';
		message = '';
	}

	function didChangeShelf(event: Event): void {
		const target = event.target as HTMLSelectElement;

		syncSelection(target.value);
		clearGripperForShelfOrCellScope();
		error = '';
		message = '';
	}

	function didChangeCell(event: Event): void {
		const target = event.target as HTMLSelectElement;

		selectedCell = target.value;
		clearGripperForShelfOrCellScope();
		error = '';
		message = '';
	}

	function didChangeGripperCalibration(event: Event): void {
		const target = event.target as HTMLInputElement;

		isGripperCalibrationSelected = target.checked;
		error = '';
		message = '';
	}

	async function didClickMeasureGripper(): Promise<void> {
		isMeasuringGripper = true;
		error = '';
		message = '';

		try {
			const result = await calibrateGripperOpenPosition(selectedSide === '' ? undefined : selectedSide);
			measuredGripperResult = result;
			message = formatGripperResult(result);
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to measure the gripper open position.'));
		} finally {
			isMeasuringGripper = false;
		}
	}

	function formatGripperResult(result: GripperOpenPositionResult | null | undefined): string {
		if (result === null || result === undefined) {
			return '-';
		}

		const stops = result.samples
			.map((sample) =>
				t('{side} stop {stop}', {
					side: sideLabel(sideIndex(sample.side) ?? 0, vocabulary).toLowerCase(),
					stop: sample.stop_position ?? '-'
				})
			)
			.join(', ');
		const target = result.open_position === null ? t('not measured') : String(result.open_position);
		const outcome = result.applied ? t('saved') : t('kept');
		const skipped = result.skipped.length > 0 ? ` (${result.skipped.join('; ')})` : '';

		return t('open position {previous} -> {target}, {outcome}; {stops}{skipped}', {
			previous: result.previous_open_position,
			target,
			outcome,
			stops,
			skipped
		});
	}

	async function didChangeZStall(event: Event): Promise<void> {
		const target = event.target as HTMLInputElement;
		const requested = target.checked;

		isSavingZStall = true;

		try {
			isZStallEnabled = await saveLaserZStallEnabled(requested);
		} catch (err) {
			target.checked = isZStallEnabled;
			postToast('error', err instanceof Error ? err.message : t('Failed to save the grip edge setting.'));
		} finally {
			isSavingZStall = false;
		}
	}

	async function didClickStart(): Promise<void> {
		if (browser === false) {
			return;
		}

		activeRequestedScope = getRequestedScope();
		measuredGripperResult = null;

		didCloseStream();
		isConnecting = true;
		error = '';
		message = '';

		// The only request that may start motion. The stream, its reconnects and its error
		// probes all subscribe only, so a dropped connection can never start a second run.
		await refreshStreamAuthentication();
		const startError = await getLaserAutoCalibrationStreamError(activeRequestedScope, {
			reportNetworkFailure: true
		});

		if (startError !== null) {
			// Status 0 is a lost response, not a refusal: the server may have started the run
			// before the connection dropped. Attach (subscribe only) to a live run of this scope
			// so it keeps its stream and Abort; never send a second start-capable request.
			let startedSnapshot: LaserAutoCalibrationSnapshot | null = null;

			if (startError.status === 0) {
				try {
					const status = await getLaserAutoCalibrationStatus();

					if (
						shouldAutoConnect(status) === true &&
						buildLaserAutoCalibrationStreamUrl(getSnapshotRequestedScope(status)) ===
							buildLaserAutoCalibrationStreamUrl(activeRequestedScope)
					) {
						startedSnapshot = status;
					}
				} catch {
					// Show the start error below.
				}
			}

			if (startedSnapshot === null) {
				isConnecting = false;
				error = startError.message;
				return;
			}

			snapshot = startedSnapshot;
			didConnectStream();
			return;
		}

		// Seed the running state so a stream error before the first event reconnects
		// instead of dropping a run that is already moving the robot.
		try {
			snapshot = await getLaserAutoCalibrationStatus();
		} catch {
			// The stream's first event carries the same snapshot.
		}

		didConnectStream();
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
			// A rejected refresh clears the session; sign in once more, as the stream
			// helper does. If that fails too, the start request reports the rejection.
			try {
				await loginAsDeveloper();
			} catch {
				// The start request reports the rejection.
			}
		}
	}

	function didConnectStream(): void {
		didCloseStream();
		isConnecting = true;
		error = '';
		message = '';

		const nextStream = createReconnectingEventSource({
			path: () =>
				buildLaserAutoCalibrationStreamUrl(activeRequestedScope ?? getRequestedScope(), {
					subscribeOnly: true
				}),
			onOpen: didOpenStream,
			onError: didReceiveStreamError,
			events: {
				snapshot: didReceiveSnapshot
			}
		});
		stream = nextStream;
		nextStream.connect();
	}

	async function refreshStorageGrid(): Promise<void> {
		try {
			storageGrid = await getStorageGrid();
			syncScopeSelection(getSnapshotRequestedScope(snapshot));
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to reload the storage grid.'));
		}
	}

	async function didClickDecision(decision: LaserAutoCalibrationDecision): Promise<void> {
		const sessionId = snapshot?.session_id ?? null;

		if (sessionId === null) {
			return;
		}

		isDeciding = true;
		error = '';
		message = '';

		try {
			snapshot = await decideLaserAutoCalibration(sessionId, decision);

			if (decision === 'discard') {
				message = 'Scan discarded. Nothing changed.';
				return;
			}

			message =
				decision === 'apply'
					? 'Scan applied. The cells moved to where the scan found them.'
					: 'Cells kept. The tool constants were re-taught.';
			await refreshStorageGrid();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to save the calibration decision.'));

			// A refusal keeps the held result, a failed commit ends the run: show whichever it is.
			try {
				snapshot = await getLaserAutoCalibrationStatus();
			} catch {
				// The toast above already reports the failure.
			}
		} finally {
			isDeciding = false;
		}
	}

	function signed(value: number): string {
		return `${value > 0 ? '+' : ''}${value.toFixed(2)}`;
	}

	function cellRef(cell: { shelf_idx: number; cell_idx: number }): string {
		return `${cell.shelf_idx}:${cell.cell_idx}`;
	}

	function pinLabel(pin: string): string {
		switch (pin) {
			case 'rotation':
				return t('rotation');
			case 'laser_offset_x':
				return t('laser offset x');
			case 'laser_offset_y':
				return t('laser offset y');
			case 'scan_pose_stage':
				return t('scan pose stage');
			case 'scan_pose_z_delta':
				return t('scan pose z');
			case 'z_place':
				return t('z place');
			default:
				return pin;
		}
	}

	function hasReportRow(pick: (report: LaserAutoCalibrationSideChangeReport) => boolean): boolean {
		return reportSides.some((report) => report !== null && pick(report));
	}

	function isClampMarked(cell: LaserAutoCalibrationSideChangeReport['clamped_cells'][number]): boolean {
		return cell.over_threshold && !cell.accepted && !cell.is_new;
	}

	async function didClickAbort(): Promise<void> {
		isAborting = true;
		error = '';
		message = t('Abort requested.');

		if (snapshot !== null) {
			snapshot = {
				...snapshot,
				current_stage: 'cancelling'
			};
		}

		try {
			snapshot = await abortLaserAutoCalibration();

			if (snapshot !== null) {
				if (snapshot.requested_scope !== undefined) {
					activeRequestedScope = snapshot.requested_scope;
				}

				syncScopeSelection(getSnapshotRequestedScope(snapshot));
			}
		} catch (err) {
			message = '';
			error = err instanceof Error ? err.message : t('Failed to abort auto calibration.');
		} finally {
			isAborting = false;
		}
	}
</script>

{#if isLoading === true}
	<p>{t('loading auto calibration status...')}</p>
{:else}
	<div class="scroll-x">
		<table>
			<thead>
				<tr>
					<th colspan="3">{t('scan selection')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<td colspan="3">
						<label class="all-toggle">
							<input
								type="checkbox"
								checked={isAllSelected}
								onchange={didChangeAll}
								disabled={isSelectionDisabled}
							/>
							<span>{t('calibrate all')}</span>
						</label>
					</td>
				</tr>
				<tr>
					<td>
						<div class="selection-field">
							<span class="field-label">{t('side')}</span>
							<select
								value={selectedSide}
								onchange={didChangeSide}
								disabled={isAllSelected === true || isSelectionDisabled || storageGrid === null}
							>
								<option value="">-</option>
								<option value="front_module">{t('{side} module', { side: sideLabel(0, vocabulary).toLowerCase() })}</option>
								<option value="back_module">{t('{side} module', { side: sideLabel(1, vocabulary).toLowerCase() })}</option>
							</select>
						</div>
					</td>
					<td>
						<div class="selection-field">
							<span class="field-label">{t('shelf')}</span>
							<select
								value={selectedShelf}
								onchange={didChangeShelf}
								disabled={isAllSelected === true ||
									isSelectionDisabled ||
									storageGrid === null ||
									selectedSide === ''}
							>
								<option value="">-</option>
								{#each getShelves() as shelf}
									<option value={String(shelf.shelf_idx)}>{shelf.shelf_idx}</option>
								{/each}
							</select>
						</div>
					</td>
					<td>
						<div class="selection-field">
							<span class="field-label">{t('cell')}</span>
							<select
								value={selectedCell}
								onchange={didChangeCell}
								disabled={isAllSelected === true ||
									isSelectionDisabled ||
									storageGrid === null ||
									selectedShelf === ''}
							>
								<option value="">-</option>
								{#each getCells() as cell}
									<option value={String(cell.cell_idx)}>{cell.cell_idx}</option>
								{/each}
							</select>
						</div>
					</td>
				</tr>
				<tr>
					<td colspan="3">
						<div class="actions">
							<label class="all-toggle">
								<input
									type="checkbox"
									checked={isGripperCalibrationSelected}
									onchange={didChangeGripperCalibration}
									disabled={isGripperCalibrationDisabled}
								/>
								<span>{t('gripper open position')}</span>
							</label>
							<button
								type="button"
								onclick={didClickMeasureGripper}
								disabled={isMeasuringGripper === true || isSelectionDisabled === true}
							>
								{t('measure now')}
							</button>
						</div>
					</td>
				</tr>
				<tr>
					<td colspan="3">
						<label class="all-toggle">
							<input
								type="checkbox"
								checked={isZStallEnabled}
								onchange={didChangeZStall}
								disabled={isSavingZStall === true || isSelectionDisabled === true}
							/>
							<span>{t('grip edge z')}</span>
						</label>
					</td>
				</tr>
				<tr>
					<td colspan="3">
						<div class="actions">
							<button type="button" onclick={didClickStart} disabled={isStartDisabled}>
								{t('calibrate')}
							</button>
							<button
								type="button"
								onclick={didClickAbort}
								disabled={isAborting === true || isSessionActive === false}
							>
								{t('abort')}
							</button>
						</div>
					</td>
				</tr>
			</tbody>
		</table>
	</div>

	{#if snapshot && snapshot.session_id !== null}
		<div class="scroll-x result-table">
			<table>
				<thead>
					<tr>
						<th>{t('auto results')}</th>
						<th>{sideLabel(0, vocabulary).toLowerCase()} / x</th>
						<th>{sideLabel(1, vocabulary).toLowerCase()} / y</th>
					</tr>
				</thead>
				<tbody>
					<tr>
						<td>{t('state')}</td>
						<td colspan="2">{snapshot?.state ?? 'idle'}</td>
					</tr>
					<tr>
						<td>{t('requested scope')}</td>
						<td colspan="2">{getSnapshotRequestedScope(snapshot).mode}</td>
					</tr>
					<tr>
						<td>{t('current stage')}</td>
						<td colspan="2">{snapshot?.current_stage ?? '-'}</td>
					</tr>
					<tr>
						<td>{t('scouted shelves')}</td>
						<td>{snapshot?.front_scouted_shelf_count ?? 0}</td>
						<td>{snapshot?.back_scouted_shelf_count ?? 0}</td>
					</tr>
					<tr>
						<td>{t('candidate cells')}</td>
						<td>{snapshot?.front_candidate_count ?? 0}</td>
						<td>{snapshot?.back_candidate_count ?? 0}</td>
					</tr>
					{#if shelvesWithoutCandidates[0].length > 0 || shelvesWithoutCandidates[1].length > 0}
						<tr class="warning">
							<td>{t('shelves without candidates (y)')}</td>
							<td>{shelvesWithoutCandidates[0].map((y) => y.toFixed(0)).join(', ') || '-'}</td>
							<td>{shelvesWithoutCandidates[1].map((y) => y.toFixed(0)).join(', ') || '-'}</td>
						</tr>
					{/if}
					<tr>
						<td>{t('confirmed cells')}</td>
						<td>{snapshot?.front_detected_cell_count ?? 0}</td>
						<td>{snapshot?.back_detected_cell_count ?? 0}</td>
					</tr>
					{#if gripperResult !== null}
						<tr>
							<td>{t('gripper open position')}</td>
							<td colspan="2">{formatGripperResult(gripperResult)}</td>
						</tr>
					{/if}
					{#if changeReport !== null}
						<tr>
							<td>{t('scan result')}</td>
							<td colspan="2">
								{#if changeReport.outcome === 'pending'}
									{t('waiting for a decision')}
								{:else if changeReport.outcome === 'applied'}
									{t('applied as scanned')}
								{:else if changeReport.outcome === 'retaught'}
									{t('cells kept, tool constants re-taught')}
								{:else}
									{t('discarded, nothing changed')}
								{/if}
							</td>
						</tr>
						<tr>
							<td>{t('mode')}</td>
							{#each reportSides as report}
								<td>
									{#if report === null}
										-
									{:else if report.mode === 'follow'}
										{t('following the scan')}
									{:else}
										{t('teaching the tool constants')}
									{/if}
								</td>
							{/each}
						</tr>
						{#if hasReportRow((report) => report.in_service_count > 0)}
							<tr>
								<td class:warning={hasReportRow((report) => report.reasons.includes('few_cells_matched'))}>
									{t('cells in service found')}
								</td>
								{#each reportSides as report}
									<td class:warning={report?.reasons.includes('few_cells_matched') === true}>
										{report === null ? '-' : `${report.in_service_matched_count} / ${report.in_service_count}`}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.common_shift_x_mm !== null && report.common_shift_y_mm !== null)}
							<tr>
								<td class:warning={hasReportRow((report) => report.common_shift_over_threshold)}>
									{t('common xy shift (mm)')}
								</td>
								{#each reportSides as report}
									<td class:warning={report?.common_shift_over_threshold === true}>
										{report === null || report.common_shift_x_mm === null || report.common_shift_y_mm === null
											? '-'
											: `${signed(report.common_shift_x_mm)}, ${signed(report.common_shift_y_mm)}`}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.shelf_depth_changes.length > 0)}
							<tr>
								<td class:warning={hasReportRow((report) => report.shelf_depth_changes.some((shelf) => shelf.over_threshold))}>
									{t('depth change by shelf (mm)')}
								</td>
								{#each reportSides as report}
									<td>
										{#each report?.shelf_depth_changes ?? [] as shelf, index}
											{index > 0 ? ', ' : ''}<span class:warning={shelf.over_threshold}>{shelf.shelf_idx}: {signed(shelf.median_mm)}</span>
										{:else}
											-
										{/each}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.clamped_cells.length > 0)}
							<tr>
								<td class:warning={hasReportRow((report) => report.clamped_cells.some(isClampMarked))}>
									{t('cells at the z limit (shortfall mm)')}
								</td>
								{#each reportSides as report}
									<td>
										{#each report?.clamped_cells ?? [] as cell, index}
											{index > 0 ? ', ' : ''}<span class:warning={isClampMarked(cell)}>{cellRef(cell)} {cell.shortfall_mm.toFixed(2)}</span>
										{:else}
											-
										{/each}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.manual_cells.some((cell) => cell.replaced))}
							<tr>
								<td class="warning">{t('hand-set cells replaced (scan - hand-set, x, y, z mm)')}</td>
								{#each reportSides as report}
									<td class:warning={report?.manual_cells.some((cell) => cell.replaced) === true}>
										{(report?.manual_cells ?? [])
											.filter((cell) => cell.replaced)
											.map((cell) => `${cellRef(cell)} (${signed(cell.dx_mm)}, ${signed(cell.dy_mm)}, ${signed(cell.dz_mm)})`)
											.join(', ') || '-'}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.new_cells.length > 0)}
							<tr>
								<td>{t('new cells (x, y mm)')}</td>
								{#each reportSides as report}
									<td>
										{(report?.new_cells ?? [])
											.map(
												(cell) =>
													`${cellRef(cell)} (${cell.x_mm.toFixed(1)}, ${cell.y_mm.toFixed(1)})${cell.disabled ? ` ${t('disabled')}` : ''}`
											)
											.join(', ') || '-'}
									</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.missing_cells.length > 0)}
							<tr>
								<td>{t('cells the scan did not find')}</td>
								{#each reportSides as report}
									<td>{(report?.missing_cells ?? []).map(cellRef).join(', ') || '-'}</td>
								{/each}
							</tr>
						{/if}
						{#if hasReportRow((report) => report.changed_pins.length > 0)}
							<tr>
								<td class="warning">{t('changed tool settings')}</td>
								{#each reportSides as report}
									<td class:warning={(report?.changed_pins.length ?? 0) > 0}>{(report?.changed_pins ?? []).map(pinLabel).join(', ') || '-'}</td>
								{/each}
							</tr>
						{/if}
						{#if isDecisionPending === true}
							<tr>
								<td colspan="3">
									<p>{t('The scan differs from the stored cells. Check the changes, then choose.')}</p>
									<div class="actions">
										<button type="button" onclick={() => didClickDecision('apply')} disabled={isDeciding === true}>
											{t('Apply as scanned')}
										</button>
										{#if changeReport.offered_decisions.includes('reteach')}
											<button type="button" onclick={() => didClickDecision('reteach')} disabled={isDeciding === true}>
												{t('Keep cells, re-teach')}
											</button>
										{/if}
										<button type="button" onclick={() => didClickDecision('discard')} disabled={isDeciding === true}>
											{t('Discard scan')}
										</button>
									</div>
									<ul class="decision-help">
										<li>{t('Apply as scanned: the cells move to where the scan found them.')}</li>
										{#if changeReport.offered_decisions.includes('reteach')}
											<li>{t('Keep cells, re-teach: the cells stay where they are; the tool constants are refitted to them.')}</li>
										{/if}
										<li>{t('Discard scan: nothing changes. Run the calibration again to rescan.')}</li>
									</ul>
								</td>
							</tr>
						{/if}
					{/if}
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
{/if}

<style>
	.result-table {
		margin-top: 1.5em;
	}

	.warning td,
	td.warning,
	span.warning {
		color: #c40000;
	}

	.decision-help {
		margin: 0.75em 0 0;
		padding-left: 1.25em;
	}

	.actions {
		display: flex;
		gap: 1rem;
	}

	.all-toggle {
		display: flex;
		align-items: center;
		gap: 0.5rem;
	}

	.field-label {
		display: inline-block;
	}

	.selection-field {
		display: flex;
		align-items: center;
		gap: 0.75rem;
	}
</style>

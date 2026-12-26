<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		abortLaserAutoCalibration,
		buildLaserAutoCalibrationStreamUrl,
		calibrateGripperOpenPosition,
		getCherryPickerShelfAssignment,
		getLaserAutoCalibrationStatus,
		getLaserAutoCalibrationStreamError,
		getLaserZStallEnabled,
		getStorageGrid,
		saveLaserZStallEnabled,
		type GripperOpenPositionResult,
		type LaserAutoCalibrationCellRef,
		type LaserAutoCalibrationRequest,
		type LaserAutoCalibrationSideChangeReport,
		type LaserAutoCalibrationSnapshot,
		type StorageGrid,
		type TrayDimensionsAxis,
		type TrayDimensionsRow
	} from '$lib/api';
	import { formatLaserFailure, normalizeLaserAutoCalibrationSnapshot } from '$lib/api';
	import { activeVocabulary, activeVocabularyStore, sideIndex, sideLabel, type SideIndex } from '$lib/side';
	import { createReconnectingEventSource, type ReconnectingEventSource } from '$lib/sse';
	import { developerPin, ensureValidToken, isAuthenticated, loginAsDeveloper } from '$lib/auth';
	import { postToast } from '$lib/toasts';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { t } from '$lib/i18n.svelte';

	// Tray holes sit 40 to 46 mm above their shelf edge, and shelves are further apart than this.
	const MAX_HOLE_HEIGHT_ABOVE_EDGE_MM = 75;

	let vocabulary = $state(activeVocabulary());
	$effect(() => activeVocabularyStore.subscribe((v) => {
		vocabulary = v;
	}));

	let snapshot = $state<LaserAutoCalibrationSnapshot | null>(null);
	let storageGrid = $state<StorageGrid | null>(null);
	// The front shelf the cherry picker works over; null when it has none.
	let cherryPickerShelf = $state<number | null>(null);
	let error = $state<string>('');
	let message = $state<string>('');
	let isLoading = $state<boolean>(true);
	let isConnecting = $state<boolean>(false);
	let isStreamOpen = $state<boolean>(false);
	let isAborting = $state<boolean>(false);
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

	const isSelectionDisabled = $derived.by(() => {
		return (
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
	// Indexed front, back; a side the run did not apply is null.
	const sideReports = $derived(
		[0, 1].map(
			(index) => snapshot?.change_report?.sides.find((side) => sideIndex(side.side) === index) ?? null
		)
	);
	const hasChangeReport = $derived(sideReports.some((report) => report !== null));
	// The sides the run covers, front first: the results show no column for the other one.
	const scannedSides = $derived.by((): SideIndex[] => {
		const side = sideIndex(getSnapshotRequestedScope(snapshot).side ?? '');
		return side === null ? [0, 1] : [side];
	});
	// Grouped front, back; within a side by grid shelf.
	const trayDimensionSides = $derived.by(() => {
		const bySide: [TrayDimensionsRow[], TrayDimensionsRow[]] = [[], []];
		for (const row of snapshot?.tray_dimensions ?? []) {
			const side = sideIndex(row.side);
			if (side !== null) {
				bySide[side].push(row);
			}
		}
		return bySide
			.map((rows, index) => ({
				index: index as 0 | 1,
				rows: [...rows].sort(
					(a, b) => a.shelf_idx - b.shelf_idx || a.analysis_shelf_idx - b.analysis_shelf_idx
				)
			}))
			.filter((group) => group.rows.length > 0);
	});
	const emptyShelves = $derived.by(() => {
		const bySide: [string[], string[]] = [[], []];
		const isShelfRun = typeof getSnapshotRequestedScope(snapshot).shelf_idx === 'number';
		for (const edge of snapshot?.shelf_edges ?? []) {
			const side = sideIndex(edge.side);
			if (edge.candidate_count !== 0 || side === null) {
				continue;
			}
			const shelf = findShelfAtEdge(side, edge.y_mm);
			// The cherry picker's shelf normally holds no trays, so a side run finding none there is expected.
			if (side === 0 && shelf !== null && shelf === cherryPickerShelf && isShelfRun === false) {
				continue;
			}
			bySide[side].push(
				shelf === null
					? t('shelf at y {y}', { y: edge.y_mm.toFixed(0) })
					: t('shelf {shelf}', { shelf })
			);
		}
		return bySide;
	});

	const isStartDisabled = $derived.by(() => {
		if (isConnecting === true || isStreamOpen === true || isStreamReconnecting === true) {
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
			// Only decides how the results show that shelf, so a failed read is not reported.
			void getCherryPickerShelfAssignment()
				.then((assignment) => {
					cherryPickerShelf = assignment.shelf_idx;
				})
				.catch(() => undefined);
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
			currentSnapshot.state === 'failed'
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

			if (snapshot.state === 'completed' || snapshot.state === 'failed') {
				// The apply may have added, removed or kept cells: the pickers read the new grid.
				void getStorageGrid()
					.then((nextStorageGrid) => {
						storageGrid = nextStorageGrid;
					})
					.catch(() => undefined);
			}

			if (snapshot.state === 'completed') {
				message = t('Laser auto calibration completed.');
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

	function formatCells(cells: LaserAutoCalibrationCellRef[] | undefined): string {
		if (cells === undefined || cells.length === 0) {
			return '-';
		}

		return cells.map((cell) => `${cell.shelf_idx}:${cell.cell_idx}`).join(', ');
	}

	function formatRunState(currentSnapshot: LaserAutoCalibrationSnapshot): string {
		const { state, current_stage: stage } = currentSnapshot;

		return stage === null || stage === state ? state : `${state}: ${stage}`;
	}

	// The scan reports a shelf by its edge height; the grid shelf is the one whose holes sit just above it.
	// A shelf or cell run was asked for one shelf and records the hole centre as its edge, so it names that shelf.
	function findShelfAtEdge(side: SideIndex, edgeY: number): number | null {
		const requestedShelf: unknown = getSnapshotRequestedScope(snapshot).shelf_idx;
		if (typeof requestedShelf === 'number') {
			return requestedShelf;
		}

		const shelves = getShelvesForSide(side === 1 ? 'back_module' : 'front_module');
		const shelf = shelves.find((candidate) =>
			candidate.cells.some((cell) => {
				const height = (cell.calibration_point?.y ?? -Infinity) - edgeY;
				return height > 0 && height < MAX_HOLE_HEIGHT_ABOVE_EDGE_MM;
			})
		);

		return shelf?.shelf_idx ?? null;
	}

	function formatCellCount(side: SideIndex): string {
		const found =
			(side === 0 ? snapshot?.front_detected_cell_count : snapshot?.back_detected_cell_count) ?? 0;

		return hasChangeReport ? `${found} / ${sideReports[side]?.cell_count ?? '-'}` : String(found);
	}

	function formatLayout(report: LaserAutoCalibrationSideChangeReport | null): string {
		if (report === null) {
			return '-';
		}

		if (report.layout_changed === false) {
			return t('unchanged');
		}

		const bins = report.cleared_bin_count ?? 0;
		const changes = [t('sizes reset')];
		if (report.cleared_item_location_count > 0) {
			changes.push(t('item locations cleared: {count}', { count: report.cleared_item_location_count }));
		}
		if (bins > 0) {
			changes.push(t('multi-item bins cleared: {count}', { count: bins }));
		}

		return changes.join(', ');
	}

	function formatMillimeters(value: number | null): string {
		if (value === null) {
			return '-';
		}

		return Number.isInteger(value) ? String(value) : value.toFixed(1);
	}

	// A measured value the stage did not write into the cells reads muted.
	function isReportOnly(row: TrayDimensionsRow, axis: TrayDimensionsAxis, value: number | null): boolean {
		return value !== null && row.applied.includes(axis) === false;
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
		<!-- The run and its tray dimensions, side by side when the screen allows. -->
		<div class="scroll-x results">
			<table>
				<thead>
					<tr>
						<th>{t('auto results')}</th>
						{#each scannedSides as side (side)}
							<th>{sideLabel(side, vocabulary).toLowerCase()}</th>
						{/each}
					</tr>
				</thead>
				<tbody>
					<tr>
						<td>{t('state')}</td>
						<td colspan={scannedSides.length}>{formatRunState(snapshot)}</td>
					</tr>
					<tr>
						<td>{t('requested scope')}</td>
						<td colspan={scannedSides.length}>{getSnapshotRequestedScope(snapshot).mode}</td>
					</tr>
					<tr>
						<td>{t('shelves found')}</td>
						{#each scannedSides as side (side)}
							<td>{(side === 0 ? snapshot.front_scouted_shelf_count : snapshot.back_scouted_shelf_count) ?? 0}</td>
						{/each}
					</tr>
					{#if scannedSides.some((side) => emptyShelves[side].length > 0)}
						<tr class="warning">
							<td>{t('no trays found on')}</td>
							{#each scannedSides as side (side)}
								<td>{emptyShelves[side].join(', ') || '-'}</td>
							{/each}
						</tr>
					{/if}
					<tr>
						<td>{hasChangeReport ? t('cells found / stored') : t('cells found')}</td>
						{#each scannedSides as side (side)}
							<td>{formatCellCount(side)}</td>
						{/each}
					</tr>
					{#if hasChangeReport}
						<tr>
							<td>{t('layout')}</td>
							{#each scannedSides as side (side)}
								<td>{formatLayout(sideReports[side])}</td>
							{/each}
						</tr>
						{#each [
							{ label: 'new cells', cells: (report: LaserAutoCalibrationSideChangeReport | null) => report?.new_cells },
							{ label: 'removed cells', cells: (report: LaserAutoCalibrationSideChangeReport | null) => report?.removed_cells },
							{ label: 'not found, kept', cells: (report: LaserAutoCalibrationSideChangeReport | null) => report?.kept_cells },
							{ label: 'stored at the depth limit', cells: (report: LaserAutoCalibrationSideChangeReport | null) => report?.clamped_cells },
							{ label: 'depth from the shelf median', cells: (report: LaserAutoCalibrationSideChangeReport | null) => report?.estimated_depth_cells }
						] as row (row.label)}
							{#if sideReports.some((report) => (row.cells(report)?.length ?? 0) > 0)}
								<tr>
									<td>{t(row.label)}</td>
									{#each scannedSides as side (side)}
										<td>{formatCells(row.cells(sideReports[side]))}</td>
									{/each}
								</tr>
							{/if}
						{/each}
					{/if}
					{#if gripperResult !== null}
						<tr>
							<td>{t('gripper open position')}</td>
							<td colspan={scannedSides.length}>{formatGripperResult(gripperResult)}</td>
						</tr>
					{/if}
				</tbody>
			</table>

			{#each trayDimensionSides as group (group.index)}
				<table>
					<thead>
						<tr>
							<th colspan="4">
								{t('tray dimensions, {side} (mm)', { side: sideLabel(group.index, vocabulary).toLowerCase() })}
							</th>
						</tr>
						<tr>
							<th>{t('shelf')}</th>
							<th class="number">{t('W')}</th>
							<th class="number">{t('H')}</th>
							<th class="number">{t('L')}</th>
						</tr>
					</thead>
					<tbody>
						{#each group.rows as row (`${row.shelf_idx}:${row.analysis_shelf_idx}`)}
							<tr>
								<td>{row.shelf_idx}</td>
								{#each [
									{ axis: 'width' as const, value: row.width_mm },
									{ axis: 'height' as const, value: row.height_mm },
									{ axis: 'length' as const, value: row.length_mm }
								] as cell (cell.axis)}
									{#if cell.axis === 'height' && row.height_source === 'manual'}
										<td class="number">{t('manual')}</td>
									{:else if isReportOnly(row, cell.axis, cell.value)}
										<td class="number muted" title={t('measured, not written to the cells')}>
											{formatMillimeters(cell.value)}
										</td>
									{:else}
										<td class="number">{formatMillimeters(cell.value)}</td>
									{/if}
								{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			{/each}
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
	.results {
		display: flex;
		flex-wrap: wrap;
		align-items: flex-start;
		gap: 1em;
		margin-top: 1.5em;
	}

	.number {
		text-align: right;
	}

	.warning td {
		color: #c40000;
	}

	.muted {
		color: rgba(0, 0, 0, 0.5);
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

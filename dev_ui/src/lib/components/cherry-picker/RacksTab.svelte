<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		cherryPickTube,
		deleteCherryPickerRack,
		dockCherryPickerRack,
		getBins,
		getCherryPickerRacks,
		getCherryPickerShelfAssignment,
		getCherryPickerSlots,
		getRobotCommand,
		putCherryPickerRackHome,
		registerCherryPickerRack,
		retrieveCherryPickerRack,
		runCherryPickerTubeCommand,
		storeCherryPickerRack,
		undockCherryPickerRack,
		type CellLocation,
		type CherryPickerRack,
		type CherryPickerRacks,
		type CherryPickerTubeCommand
	} from '$lib/api';
	import { generateRandomBarcode } from '$lib/barcode';
	import { t } from '$lib/i18n.svelte';
	import { activeVocabulary, sideIndex, sideLabel } from '$lib/side';
	import { postToast } from '$lib/toasts';

	// Labware racks: each registered by its own barcode (scanned or typed) and built to one of the
	// cherry picker's labware files. A rack's tray is stored at the IO box like any item, but only
	// in a Labware cell; Dock and Undock move it between there and the cherry picker's shelf.
	let racks: CherryPickerRack[] = $state([]);
	let labwareCells: CellLocation[] = $state([]);
	let labwareNames: string[] = $state([]);
	let barcode = $state('');
	let labware = $state('');
	// a new rack's wells: 'full' (each holds a tube) or 'empty'
	let fill = $state('full');
	// the cherry picker slots a rack can dock under (one cell each), and the one picked per rack
	let dockSlots: number[] = $state([]);
	let chosenSlot: Record<string, string> = $state({});
	// the robot command of each rack's queued store or retrieve, by barcode, followed until it ends
	type QueuedMove = { commandId: string; operation: 'store' | 'retrieve' };
	let queuedMoves: Record<string, QueuedMove> = $state({});
	let isSaving = $state(false);
	// Tube commands on docked racks: each takes a slot and a well of the labware in it.
	type TubeCommand = CherryPickerTubeCommand | 'cherry-pick';
	const TUBE_COMMANDS: { command: TubeCommand; label: string }[] = [
		{ command: 'pick-tube', label: 'Pick Tube' },
		{ command: 'place-tube', label: 'Place Tube' },
		{ command: 'cherry-pick', label: 'Cherry Pick' }
	];
	// as the server checks it: one row letter, then a column number from 1
	const WELL_PATTERN = /^[A-Za-z][1-9][0-9]*$/;
	let tubeInputs: Record<
		TubeCommand,
		{ slot: number | null; well: string; toSlot: number | null; toWell: string }
	> = $state({
		'pick-tube': { slot: null, well: '', toSlot: null, toWell: '' },
		'place-tube': { slot: null, well: '', toSlot: null, toWell: '' },
		'cherry-pick': { slot: null, well: '', toSlot: null, toWell: '' }
	});
	let runningTubeCommand: TubeCommand | null = $state(null);
	let refreshTimer: ReturnType<typeof setInterval> | null = null;

	const isMoving = $derived(
		Object.keys(queuedMoves).length > 0 ||
			racks.some((rack) => rack.dock_status === 'docking' || rack.dock_status === 'undocking')
	);
	const occupiedSlots = $derived(
		new Set(racks.map((rack) => rack.docked_slot_id).filter((slot) => slot !== null))
	);
	const freeLabwareCells = $derived(
		labwareCells.filter(
			(cell) =>
				racks.every(
					(rack) =>
						rack.home === null ||
						sideIndex(rack.home.side) !== sideIndex(cell.side) ||
						rack.home.shelf_idx !== cell.shelf_idx ||
						rack.home.cell_idx !== cell.cell_idx
				)
		).length
	);

	const DOCK_LABELS: Record<string, string> = {
		docking: 'Docking',
		docked: 'Docked',
		undocking: 'Undocking',
		transfer_failed: 'Lost on a move'
	};

	function cellLabel(home: CellLocation): string {
		const index = sideIndex(home.side);
		return t('{side} shelf {shelf}, cell {cell}', {
			side: index === null ? home.side : sideLabel(index, activeVocabulary()),
			shelf: String(home.shelf_idx),
			cell: String(home.cell_idx)
		});
	}

	function statusLabel(rack: CherryPickerRack): string {
		const queued = queuedMoves[rack.barcode];
		if (queued !== undefined) {
			return queued.operation === 'store' ? t('Storing') : t('Retrieving');
		}
		if (rack.dock_status !== null) {
			return t(DOCK_LABELS[rack.dock_status] ?? rack.dock_status);
		}
		return rack.home === null ? t('Not stored') : t('Stored');
	}

	async function load(): Promise<void> {
		try {
			const [rackList, bins, slots, assignment] = await Promise.all([
				getCherryPickerRacks(),
				getBins(),
				getCherryPickerSlots(),
				getCherryPickerShelfAssignment()
			]);
			racks = rackList.racks;
			labwareCells = bins.labware_cells;
			labwareNames = slots.labware;
			dockSlots = Object.keys(assignment.slot_cells ?? {}).map(Number);
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the racks.'));
		}
	}

	// Read each queued store or retrieve's robot command; once it has ended, stop following it,
	// report a failure, and read the racks again for where the rack now is.
	async function settleQueued(): Promise<void> {
		const ended: string[] = [];
		for (const [barcode, move] of Object.entries(queuedMoves)) {
			try {
				const command = await getRobotCommand(move.commandId);
				if (command.status === 'succeeded' || command.status === 'failed') {
					ended.push(barcode);
				}
				if (command.status === 'failed') {
					postToast(
						'error',
						command.result?.error ??
							(move.operation === 'store' ? t('The rack was not stored.') : t('The rack was not retrieved.'))
					);
				}
			} catch {
				// a missed read: try again on the next tick
			}
		}
		if (ended.length > 0) {
			queuedMoves = Object.fromEntries(
				Object.entries(queuedMoves).filter(([barcode]) => !ended.includes(barcode))
			);
		}
	}

	async function refresh(): Promise<void> {
		await settleQueued();
		await load();
	}

	async function save(action: () => Promise<CherryPickerRacks>, failure: string): Promise<boolean> {
		if (isSaving === true) {
			return false;
		}
		isSaving = true;
		try {
			racks = (await action()).racks;
			return true;
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : failure);
			await load();
			return false;
		} finally {
			isSaving = false;
		}
	}

	async function didSubmitRegister(event: SubmitEvent): Promise<void> {
		event.preventDefault();
		const code = barcode.trim();
		if (code === '' || labware === '') {
			postToast('error', t('Scan the rack barcode and choose its labware.'));
			return;
		}
		const didSave = await save(
			() => registerCherryPickerRack(code, labware, fill === 'full'),
			t('The rack was not registered.')
		);
		if (didSave === true) {
			barcode = '';
		}
	}

	// the robot takes the rack from the IO box to the first free Labware cell
	async function didClickStore(rack: CherryPickerRack): Promise<void> {
		let commandId = '';
		const didSave = await save(async () => {
			commandId = (await storeCherryPickerRack(rack.barcode)).command_id;
			return getCherryPickerRacks();
		}, t('The rack was not stored.'));
		if (didSave === true) {
			queuedMoves = { ...queuedMoves, [rack.barcode]: { commandId, operation: 'store' } };
		}
	}

	// the robot brings the rack from its Labware cell to the IO box
	async function didClickRetrieve(rack: CherryPickerRack): Promise<void> {
		const home = rack.home;
		if (home === null) {
			return;
		}
		let commandId = '';
		const didSave = await save(async () => {
			commandId = (await retrieveCherryPickerRack(home)).command_id;
			return getCherryPickerRacks();
		}, t('The rack was not retrieved.'));
		if (didSave === true) {
			queuedMoves = { ...queuedMoves, [rack.barcode]: { commandId, operation: 'retrieve' } };
		}
	}

	function didClickDelete(rack: CherryPickerRack): void {
		void save(() => deleteCherryPickerRack(rack.barcode), t('The rack was not deleted.'));
	}

	function didClickDock(rack: CherryPickerRack): void {
		const slot = Number(chosenSlot[rack.barcode] ?? '');
		if (Number.isInteger(slot) === false || slot < 1) {
			postToast('error', t('Choose a slot first.'));
			return;
		}
		void save(() => dockCherryPickerRack(rack.barcode, slot), t('The rack was not docked.'));
	}

	function didClickUndock(rack: CherryPickerRack): void {
		void save(() => undockCherryPickerRack(rack.barcode), t('The rack was not undocked.'));
	}

	// a person put the rack's tray back in its Labware cell: its grid comes back from the slot
	function didClickPutHome(rack: CherryPickerRack): void {
		void save(() => putCherryPickerRackHome(rack.barcode), t('The rack was not marked home.'));
	}

	function parsedNumber(value: number | null | undefined): number | null {
		return typeof value === 'number' && Number.isFinite(value) ? value : null;
	}

	// A slot number and well name, or null (after a toast) when either is missing or malformed.
	function parsedWell(slot: number | null, well: string): { slot_id: number; well: string } | null {
		const slotId = parsedNumber(slot);
		const name = well.trim();
		if (slotId === null || name === '') {
			postToast('error', t('Enter a slot and a well.'));
			return null;
		}
		if (Number.isInteger(slotId) === false || slotId < 1 || WELL_PATTERN.test(name) === false) {
			postToast('error', t('Enter a slot number from 1 and a well such as A1.'));
			return null;
		}
		return { slot_id: slotId, well: name.toUpperCase() };
	}

	// parsedWell for Pick Tube and Place Tube, where a blank well is the next one (null)
	function parsedSlotWell(slot: number | null, well: string): { slot_id: number; well: string | null } | null {
		if (well.trim() !== '') {
			return parsedWell(slot, well);
		}
		const slotId = parsedNumber(slot);
		if (slotId === null || Number.isInteger(slotId) === false || slotId < 1) {
			postToast('error', t('Enter a slot number from 1.'));
			return null;
		}
		return { slot_id: slotId, well: null };
	}

	// The server refuses a tube command while the cherry picker is moving, so only this
	// table's own command holds the buttons back.
	async function didClickExecuteTube(command: TubeCommand): Promise<void> {
		if (runningTubeCommand !== null) {
			return;
		}
		// Pick Tube fills only the "from" columns, Place Tube only the "to" columns, Cherry Pick both
		const input = tubeInputs[command];
		// a single pick or place takes a blank well as the next one; a cherry pick names both
		const parse = command === 'cherry-pick' ? parsedWell : parsedSlotWell;
		const from = command === 'place-tube' ? null : parse(input.slot, input.well);
		if (command !== 'place-tube' && from === null) {
			return;
		}
		const to = command === 'pick-tube' ? null : parse(input.toSlot, input.toWell);
		if (command !== 'pick-tube' && to === null) {
			return;
		}
		runningTubeCommand = command;
		try {
			if (command === 'cherry-pick' && from !== null && to !== null && from.well !== null && to.well !== null) {
				await cherryPickTube({
					from_slot_id: from.slot_id,
					from_well: from.well,
					to_slot_id: to.slot_id,
					to_well: to.well
				});
			} else if (command === 'pick-tube' && from !== null) {
				await runCherryPickerTubeCommand(command, from);
			} else if (command === 'place-tube' && to !== null) {
				await runCherryPickerTubeCommand(command, to);
			}
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker did not finish the command.'));
		} finally {
			runningTubeCommand = null;
			// a pick or place changes the docked rack's tubes
			await load();
		}
	}

	$effect(() => {
		if (isMoving === true && refreshTimer === null) {
			refreshTimer = setInterval(() => void refresh(), 2000);
		} else if (isMoving === false && refreshTimer !== null) {
			clearInterval(refreshTimer);
			refreshTimer = null;
		}
	});

	onDestroy(() => {
		if (refreshTimer !== null) {
			clearInterval(refreshTimer);
		}
	});

	function tubesLabel(rack: CherryPickerRack): string {
		const wells = rack.occupancy_grid.flat();
		const tubes = wells.filter((cell) => cell === 1).length;
		return `${tubes} / ${wells.length}`;
	}

	onMount(() => {
		void load();
	});
</script>

<p class="hint">
	{t('Register each rack by scanning its barcode. Put the rack in the IO box and Store it: the robot takes it to a free Labware cell. Retrieve brings it back to the IO box. Set cells to bin type Labware in the storage layout.')}
	{t('Dock moves the rack from its Labware cell to the cell under a cherry picker slot; Undock brings it back. Mark Home records a rack put back in its cell by hand after a failed move.')}
</p>
<p class="hint">
	{t('Labware cells free: {free} of {total}', {
		free: String(freeLabwareCells),
		total: String(labwareCells.length)
	})}
</p>

<form class="buttons" onsubmit={didSubmitRegister}>
	<label>
		{t('Rack barcode')}
		<input type="text" bind:value={barcode} autocomplete="off" />
	</label>
	<button type="button" onclick={() => (barcode = generateRandomBarcode())} disabled={isSaving}
		>{t('Random')}</button
	>
	<select bind:value={labware} aria-label={t('Rack labware')}>
		<option value="">{t('Choose labware')}</option>
		{#each labwareNames as name (name)}
			<option value={name}>{name}</option>
		{/each}
	</select>
	<select bind:value={fill} aria-label={t('Rack wells')}>
		<option value="full">{t('Full')}</option>
		<option value="empty">{t('Empty')}</option>
	</select>
	<button type="submit" disabled={isSaving}>{t('Register Rack')}</button>
</form>

{#if racks.length === 0}
	<p>{t('No racks registered.')}</p>
{:else}
	<div class="scroll-x">
		<table>
			<thead>
				<tr>
					<th>{t('Rack barcode')}</th>
					<th>{t('Labware')}</th>
					<th>{t('Tubes')}</th>
					<th>{t('Labware cell')}</th>
					<th>{t('Rack status')}</th>
					<th>{t('Slot')}</th>
					<th></th>
				</tr>
			</thead>
			<tbody>
				{#each racks as rack (rack.barcode)}
					{@const queued = queuedMoves[rack.barcode] !== undefined}
					<tr>
						<td>{rack.barcode}</td>
						<td>{rack.labware}</td>
						<td>{tubesLabel(rack)}</td>
						<td>{rack.home === null ? '-' : cellLabel(rack.home)}</td>
						<td class:failed={rack.dock_status === 'transfer_failed'}>{statusLabel(rack)}</td>
						<td>{rack.docked_slot_id ?? '-'}</td>
						<td>
							<div class="row-buttons">
								{#if queued}
									<!-- the robot has it queued: wait for its result -->
								{:else if rack.home === null}
									<button type="button" onclick={() => void didClickStore(rack)} disabled={isSaving}
										>{t('Store From IO Box')}</button
									>
									<button type="button" onclick={() => didClickDelete(rack)} disabled={isSaving}
										>{t('Delete')}</button
									>
								{:else if rack.dock_status === null}
									<select
										bind:value={chosenSlot[rack.barcode]}
										aria-label={t('Slot for rack {barcode}', { barcode: rack.barcode })}
									>
										<option value="">{t('Choose a slot')}</option>
										{#each dockSlots as slot (slot)}
											<option value={String(slot)} disabled={occupiedSlots.has(slot)}>{slot}</option>
										{/each}
									</select>
									<button type="button" onclick={() => didClickDock(rack)} disabled={isSaving}
										>{t('Dock')}</button
									>
									<button type="button" onclick={() => void didClickRetrieve(rack)} disabled={isSaving}
										>{t('Retrieve To IO Box')}</button
									>
								{:else if rack.dock_status === 'docked'}
									<button type="button" onclick={() => didClickUndock(rack)} disabled={isSaving}
										>{t('Undock')}</button
									>
								{:else if rack.dock_status === 'transfer_failed'}
									<button type="button" onclick={() => didClickPutHome(rack)} disabled={isSaving}
										>{t('Mark Home')}</button
									>
								{/if}
							</div>
						</td>
					</tr>
				{/each}
			</tbody>
		</table>
	</div>
{/if}

<div class="scroll-x tube-commands">
	<table>
		<thead>
			<tr>
				<th>{t('Command')}</th>
				<th>{t('From Slot')}</th>
				<th>{t('From Well')}</th>
				<th>{t('To Slot')}</th>
				<th>{t('To Well')}</th>
				<th></th>
			</tr>
		</thead>
		<tbody>
			{#each TUBE_COMMANDS as row (row.command)}
				<tr>
					<td>{t(row.label)}</td>
					{#if row.command !== 'place-tube'}
						<td>
							<input type="number" min="1" step="1" bind:value={tubeInputs[row.command].slot} />
						</td>
						<td>
							<input
								type="text"
								placeholder={row.command === 'cherry-pick' ? 'A1' : t('Next')}
								bind:value={tubeInputs[row.command].well}
							/>
						</td>
					{:else}
						<td></td>
						<td></td>
					{/if}
					{#if row.command !== 'pick-tube'}
						<td>
							<input type="number" min="1" step="1" bind:value={tubeInputs[row.command].toSlot} />
						</td>
						<td>
							<input
								type="text"
								placeholder={row.command === 'cherry-pick' ? 'A1' : t('Next')}
								bind:value={tubeInputs[row.command].toWell}
							/>
						</td>
					{:else}
						<td></td>
						<td></td>
					{/if}
					<td>
						<button
							type="button"
							onclick={() => didClickExecuteTube(row.command)}
							disabled={runningTubeCommand !== null}
						>
							{t('Execute')}
						</button>
					</td>
				</tr>
			{/each}
		</tbody>
	</table>
</div>

<style>
	.hint {
		margin-top: 0;
	}

	.buttons,
	.row-buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
		align-items: center;
	}

	.buttons {
		margin-bottom: 1em;
	}

	.tube-commands {
		margin-top: 1.5em;
	}

	.tube-commands td {
		white-space: nowrap;
	}

	.tube-commands button {
		margin-top: 0;
	}

	.tube-commands input[type='number'] {
		width: 80px;
		margin-right: 4px;
	}

	.tube-commands input[type='text'] {
		width: 60px;
	}

	/* the tray may be anywhere on its route: check it, then mark it home */
	.failed {
		color: #b91c1c;
	}
</style>

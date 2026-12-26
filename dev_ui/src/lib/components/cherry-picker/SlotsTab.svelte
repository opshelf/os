<script lang="ts">
	import { onMount } from 'svelte';
	import {
		addCherryPickerSlotLabware,
		getCherryPickerSlots,
		moveCherryPickerToSlot,
		moveCherryPickerToWell,
		removeCherryPickerSlotLabware,
		runCherryPickerTubeCommand,
		setCherryPickerLabwareOccupancy,
		setCherryPickerWellOccupancy,
		type CherryPickerSlot,
		type CherryPickerSlots,
		type CherryPickerTubeCommand
	} from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// The shelf's slots, one table each: where its origin is, the labware in it, a move over
	// its origin, and a labware to place in it.
	let slots = $state<CherryPickerSlots | null>(null);
	// the slot whose move or labware request is running
	let runningSlotId: number | null = $state(null);
	// the labware picked for each slot's Add Labware, by slot id
	let chosenLabware: Record<number, string> = $state({});
	// the well the gantry was last moved over, until another move
	let currentWell = $state<{ slotId: number; well: string } | null>(null);

	async function load(): Promise<void> {
		try {
			slots = await getCherryPickerSlots();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the cherry picker slots.'));
		}
	}

	// true when the action went through
	async function run(slotId: number, action: () => Promise<CherryPickerSlots>, failure: string): Promise<boolean> {
		if (runningSlotId !== null) {
			return false;
		}
		runningSlotId = slotId;
		try {
			slots = await action();
			return true;
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : failure);
			await load();
			return false;
		} finally {
			runningSlotId = null;
		}
	}

	function didClickMove(slot: CherryPickerSlot): void {
		currentWell = null;
		void run(slot.id, () => moveCherryPickerToSlot(slot.id), t('The cherry picker did not move to the slot.'));
	}

	async function didClickWell(slot: CherryPickerSlot, well: string): Promise<void> {
		currentWell = null;
		const didMove = await run(
			slot.id,
			() => moveCherryPickerToWell(slot.id, well),
			t('The cherry picker did not move to the well.')
		);
		if (didMove === true) {
			currentWell = { slotId: slot.id, well };
		}
	}

	// Pick the tube in the well, or place the held tube in it; either ends with the gripper
	// over the well, 40 mm above the tube top
	async function didClickTube(slot: CherryPickerSlot, well: string, command: CherryPickerTubeCommand): Promise<void> {
		currentWell = null;
		const failure =
			command === 'pick-tube'
				? t('The cherry picker did not pick the tube.')
				: t('The cherry picker did not place the tube.');
		const didRun = await run(
			slot.id,
			async () => {
				await runCherryPickerTubeCommand(command, { slot_id: slot.id, well });
				return getCherryPickerSlots();
			},
			failure
		);
		if (didRun === true) {
			currentWell = { slotId: slot.id, well };
		}
	}

	// a 1 in the labware's occupancy grid marks a well that holds a tube; a pick clears it
	// and a place sets it
	function isOccupied(slot: CherryPickerSlot, row: number, column: number): boolean {
		return slot.labware?.occupancy_grid[row]?.[column] === 1;
	}

	async function didToggleOccupied(slot: CherryPickerSlot, well: string, event: Event): Promise<void> {
		const box = event.currentTarget as HTMLInputElement;
		const occupied = box.checked;
		const didSave = await run(
			slot.id,
			() => setCherryPickerWellOccupancy(slot.id, well, occupied),
			t('The well was not marked.')
		);
		if (didSave === false) {
			// the box shows what was saved, not the click that did not go through
			box.checked = !occupied;
		}
	}

	// mark every well of the slot's labware full or empty, in one save
	function didClickMarkAll(slot: CherryPickerSlot, occupied: boolean): void {
		void run(
			slot.id,
			() => setCherryPickerLabwareOccupancy(slot.id, occupied),
			t('The labware was not marked.')
		);
	}

	// row letters from A, as the labware names its wells
	function rowLetters(rows: number): string[] {
		return Array.from({ length: rows }, (_, index) => String.fromCharCode(65 + index));
	}

	function columnNumbers(columns: number): number[] {
		return Array.from({ length: columns }, (_, index) => index + 1);
	}

	// Add Labware into an empty slot; Switch Labware in place of the labware already there
	function didClickAddLabware(slot: CherryPickerSlot): void {
		const labware = chosenLabware[slot.id] ?? '';
		if (labware === '') {
			postToast('error', t('Choose a labware first.'));
			return;
		}
		forgetWellIn(slot);
		void run(
			slot.id,
			() => addCherryPickerSlotLabware(slot.id, labware, slot.labware !== null),
			t('The labware was not added to the slot.')
		);
	}

	function didClickRemoveLabware(slot: CherryPickerSlot): void {
		forgetWellIn(slot);
		void run(slot.id, () => removeCherryPickerSlotLabware(slot.id), t('The labware was not removed from the slot.'));
	}

	// the slot's wells change with its labware, so the last well moved over is no longer shown
	function forgetWellIn(slot: CherryPickerSlot): void {
		if (currentWell?.slotId === slot.id) {
			currentWell = null;
		}
	}

	// the picked labware is the one already in the slot, so there is nothing to switch to
	function isAlreadyLoaded(slot: CherryPickerSlot): boolean {
		return slot.labware !== null && slot.labware.key === (chosenLabware[slot.id] ?? '');
	}

	function labwareLabel(slot: CherryPickerSlot): string {
		const labware = slot.labware;
		if (labware === null) {
			return t('No labware');
		}
		const name = labware.key ?? t('Changed definition');
		return `${name}: ${labware.rows} x ${labware.columns}, ${labware.pitch_mm} mm ${t('Pitch')}, ${labware.tube}`;
	}

	onMount(() => {
		void load();
	});
</script>

{#if slots?.enabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{/if}

{#each slots?.slots ?? [] as slot (slot.id)}
	<section>
		<div class="slot">
			<div class="scroll-x">
				<table>
					<thead>
						<tr>
							<th colspan="2">
								<span class="slot-heading">
									{t('Slot')} {slot.id}
									<button type="button" onclick={() => didClickMove(slot)} disabled={runningSlotId !== null}
										>{t('Move')}</button
									>
								</span>
							</th>
						</tr>
					</thead>
					<tbody>
						<tr>
							<td>{t('Origin in shelf frame (X, Y), mm')}</td>
							<td>{slot.shelf_x_mm.toFixed(2)}, {slot.shelf_y_mm.toFixed(2)}</td>
						</tr>
						<tr>
							<td>{t('Origin in gripper frame (X, Y, Z) mm')}</td>
							<td>{slot.gantry_x_mm.toFixed(2)}, {slot.gantry_y_mm.toFixed(2)}, {slot.gantry_z_mm.toFixed(2)}</td>
						</tr>
						<tr>
							<td>{t('Labware')}</td>
							<td>{labwareLabel(slot)}</td>
						</tr>
					</tbody>
				</table>
			</div>

			<div class="buttons">
				<select
					bind:value={chosenLabware[slot.id]}
					aria-label={t('Labware for slot {id}', { id: String(slot.id) })}
				>
					<option value="">{t('Choose labware')}</option>
					{#each slots?.labware ?? [] as name (name)}
						<option value={name}>{name}</option>
					{/each}
				</select>
				<button
					type="button"
					onclick={() => didClickAddLabware(slot)}
					disabled={runningSlotId !== null || isAlreadyLoaded(slot)}
					>{slot.labware === null ? t('Add Labware') : t('Switch Labware')}</button
				>
				{#if slot.labware !== null}
					<button type="button" onclick={() => didClickRemoveLabware(slot)} disabled={runningSlotId !== null}
						>{t('Remove Labware')}</button
					>
					<button type="button" onclick={() => didClickMarkAll(slot, true)} disabled={runningSlotId !== null}
						>{t('Mark Full')}</button
					>
					<button type="button" onclick={() => didClickMarkAll(slot, false)} disabled={runningSlotId !== null}
						>{t('Mark Empty')}</button
					>
				{/if}
			</div>
		</div>

		{#if slot.labware !== null}
			<div class="scroll-x wells">
				<table aria-label={t('Wells of slot {id}', { id: String(slot.id) })}>
					<thead>
						<tr>
							<th></th>
							{#each columnNumbers(slot.labware.columns) as column (column)}
								<th>{column}</th>
							{/each}
						</tr>
					</thead>
					<tbody>
						{#each rowLetters(slot.labware.rows) as row, rowIndex (row)}
							<tr>
								<th>{row}</th>
								{#each columnNumbers(slot.labware.columns) as column (column)}
									{@const well = `${row}${column}`}
									<td class:current={currentWell?.slotId === slot.id && currentWell.well === well}>
										<div class="well-name">{well}</div>
										<label class="occupied">
											<input
												type="checkbox"
												checked={isOccupied(slot, rowIndex, column - 1)}
												onchange={(event) => didToggleOccupied(slot, well, event)}
												disabled={runningSlotId !== null}
											/>
											{t('Occupied')}
										</label>
										<div class="well-buttons">
											<button
												type="button"
												onclick={() => didClickWell(slot, well)}
												disabled={runningSlotId !== null}
												aria-label={t('Move over well {well}', { well })}>{t('Move')}</button
											>
											<button
												type="button"
												onclick={() => didClickTube(slot, well, 'pick-tube')}
												disabled={runningSlotId !== null}
												aria-label={t('Pick from well {well}', { well })}>{t('Pick')}</button
											>
											<button
												type="button"
												onclick={() => didClickTube(slot, well, 'place-tube')}
												disabled={runningSlotId !== null}
												aria-label={t('Place in well {well}', { well })}>{t('Place')}</button
											>
										</div>
									</td>
								{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}
	</section>
{/each}

<style>
	/* the slot's table on the left, its labware's wells to the right; a narrow screen scrolls
	   the row sideways rather than dropping the wells below */
	section {
		display: flex;
		gap: 1.5em;
		align-items: flex-start;
		margin-bottom: 1.5em;
		overflow-x: auto;
	}

	.slot,
	.wells {
		flex-shrink: 0;
	}

	.wells td,
	.wells th {
		padding: 0.15em;
		text-align: center;
	}

	/* each well: its name and occupied box above its Move, Pick and Place buttons */
	.wells td {
		border: 1px solid #d1d5db;
		padding: 0.3em;
	}

	.occupied {
		display: flex;
		gap: 0.25em;
		align-items: center;
		justify-content: center;
		margin-bottom: 0.2em;
		white-space: nowrap;
	}

	.well-buttons {
		display: flex;
		flex-direction: column;
		gap: 0.2em;
	}

	/* the well the gantry was last moved over */
	.wells td.current {
		box-shadow: inset 0 0 0 2px #2563eb;
	}

	/* the slot's name with its Move button beside it, in the table's header cell */
	.slot-heading {
		display: flex;
		gap: 0.75em;
		align-items: center;
	}

	.buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
		align-items: center;
		margin-top: 0.5em;
	}
</style>

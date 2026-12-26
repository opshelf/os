<script lang="ts">
	import { onMount } from 'svelte';
	import {
		cherryPickTube,
		getCherryPickerSlots,
		setCherryPickerLabwareOccupancy,
		type CherryPickerSlot,
		type CherryPickerSlotLabware,
		type CherryPickerSlots
	} from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// Slot to slot transfer: every tube of the right slot's labware is moved to the same well
	// of the left slot's labware, well by well in reading order. It starts only with the same
	// labware in both slots, the right one marked full and the left one marked empty.
	let slots = $state<CherryPickerSlots | null>(null);
	let rightSlotId: number | null = $state(null);
	let leftSlotId: number | null = $state(null);
	// a Mark Full or Mark Empty save is running
	let isMarking = $state(false);
	let isRunning = $state(false);
	// Stop ends the test once the transfer under way finishes
	let isStopping = $state(false);
	let transferred = $state(0);
	let total = $state(0);
	// the well being transferred, while the test runs
	let currentWell: string | null = $state(null);

	const slotsWithLabware = $derived((slots?.slots ?? []).filter((slot) => slot.labware !== null));
	const rightSlot = $derived(slotById(rightSlotId));
	const leftSlot = $derived(slotById(leftSlotId));
	const blocker = $derived(startBlocker(rightSlot, leftSlot));

	async function load(): Promise<void> {
		try {
			slots = await getCherryPickerSlots();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the cherry picker slots.'));
		}
	}

	function slotById(id: number | null): CherryPickerSlot | null {
		return slots?.slots.find((slot) => slot.id === id) ?? null;
	}

	function occupiedCount(labware: CherryPickerSlotLabware): number {
		return labware.occupancy_grid.flat().filter((cell) => cell === 1).length;
	}

	// why the test cannot start yet; null when it can
	function startBlocker(right: CherryPickerSlot | null, left: CherryPickerSlot | null): string | null {
		if (right === null || left === null) {
			return t('Choose a right and a left slot.');
		}
		if (right.id === left.id) {
			return t('Choose two different slots.');
		}
		const from = right.labware;
		const to = left.labware;
		if (from === null || to === null) {
			return t('Both slots need labware.');
		}
		if (from.key === null || from.key !== to.key || from.rows !== to.rows || from.columns !== to.columns) {
			return t('Both slots need the same labware.');
		}
		if (occupiedCount(from) !== from.rows * from.columns) {
			return t('Mark the right labware full first.');
		}
		if (occupiedCount(to) !== 0) {
			return t('Mark the left labware empty first.');
		}
		return null;
	}

	// every well of the labware in reading order: A1, A2, ... then B1, ...
	function wellsOf(labware: CherryPickerSlotLabware): string[] {
		const wells: string[] = [];
		for (let row = 0; row < labware.rows; row += 1) {
			for (let column = 1; column <= labware.columns; column += 1) {
				wells.push(`${String.fromCharCode(65 + row)}${column}`);
			}
		}
		return wells;
	}

	async function didClickMark(slot: CherryPickerSlot | null, occupied: boolean): Promise<void> {
		if (slot === null || isMarking || isRunning) {
			return;
		}
		isMarking = true;
		try {
			slots = await setCherryPickerLabwareOccupancy(slot.id, occupied);
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The labware was not marked.'));
			await load();
		} finally {
			isMarking = false;
		}
	}

	async function didClickStart(): Promise<void> {
		const from = rightSlot;
		const to = leftSlot;
		if (blocker !== null || from?.labware == null || to === null || isRunning) {
			return;
		}
		const wells = wellsOf(from.labware);
		isRunning = true;
		isStopping = false;
		transferred = 0;
		total = wells.length;
		try {
			for (const well of wells) {
				if (isStopping) {
					break;
				}
				currentWell = well;
				await cherryPickTube({ from_slot_id: from.id, from_well: well, to_slot_id: to.id, to_well: well });
				transferred += 1;
			}
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cherry picker did not move the tube.'));
		} finally {
			isRunning = false;
			isStopping = false;
			currentWell = null;
			await load();
		}
	}

	function didClickStop(): void {
		isStopping = true;
	}

	function labwareLabel(slot: CherryPickerSlot | null): string {
		const labware = slot?.labware ?? null;
		if (labware === null) {
			return t('No labware');
		}
		const name = labware.key ?? t('Changed definition');
		return `${name}: ${t('{count} of {total} wells occupied', {
			count: String(occupiedCount(labware)),
			total: String(labware.rows * labware.columns)
		})}`;
	}

	onMount(() => {
		void load();
	});
</script>

{#if slots?.enabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{:else}
	<section>
		<h3>{t('Slot to slot transfer')}</h3>
		<p>
			{t('Moves every tube from the right slot to the same well of the left slot, well by well.')}
			{t('Both slots need the same labware: mark the right one full and the left one empty first.')}
		</p>

		<table>
			<tbody>
				<tr>
					<td>{t('Right slot (full)')}</td>
					<td>
						<select bind:value={rightSlotId} disabled={isRunning} aria-label={t('Right slot (full)')}>
							<option value={null}>{t('Choose a slot')}</option>
							{#each slotsWithLabware as slot (slot.id)}
								<option value={slot.id}>{t('Slot')} {slot.id}</option>
							{/each}
						</select>
					</td>
					<td>{labwareLabel(rightSlot)}</td>
					<td>
						<button
							type="button"
							onclick={() => didClickMark(rightSlot, true)}
							disabled={rightSlot?.labware == null || isMarking || isRunning}>{t('Mark Full')}</button
						>
					</td>
				</tr>
				<tr>
					<td>{t('Left slot (empty)')}</td>
					<td>
						<select bind:value={leftSlotId} disabled={isRunning} aria-label={t('Left slot (empty)')}>
							<option value={null}>{t('Choose a slot')}</option>
							{#each slotsWithLabware as slot (slot.id)}
								<option value={slot.id}>{t('Slot')} {slot.id}</option>
							{/each}
						</select>
					</td>
					<td>{labwareLabel(leftSlot)}</td>
					<td>
						<button
							type="button"
							onclick={() => didClickMark(leftSlot, false)}
							disabled={leftSlot?.labware == null || isMarking || isRunning}>{t('Mark Empty')}</button
						>
					</td>
				</tr>
			</tbody>
		</table>

		<div class="buttons">
			<button type="button" onclick={didClickStart} disabled={blocker !== null || isMarking || isRunning}
				>{t('Start Test')}</button
			>
			<button type="button" onclick={didClickStop} disabled={!isRunning || isStopping}>{t('Stop')}</button>
		</div>

		{#if isRunning}
			<p>
				{t('Transferring {well}: {count} of {total} done.', {
					well: currentWell ?? '',
					count: String(transferred),
					total: String(total)
				})}
				{#if isStopping}
					{t('Stopping after this tube.')}
				{/if}
			</p>
		{:else if total > 0}
			<p>{t('Transferred {count} of {total} tubes.', { count: String(transferred), total: String(total) })}</p>
		{/if}
		{#if !isRunning && blocker !== null}
			<p class="blocker">{blocker}</p>
		{/if}
	</section>
{/if}

<style>
	h3 {
		margin-top: 0;
	}

	td {
		padding: 0.25em 0.75em 0.25em 0;
	}

	.buttons {
		display: flex;
		gap: 0.5em;
		margin-top: 1em;
	}

	.blocker {
		color: #a00;
	}
</style>

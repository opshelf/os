<script lang="ts">
	import { onMount } from 'svelte';
	import {
		assignCherryPickerShelf,
		clearCherryPickerShelf,
		getCherryPickerShelfAssignment,
		type CherryPickerShelfAssignment
	} from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// Which front-module shelf of the storage grid the cherry picker works over. Its cells then
	// take docked trays only. Slot n sits over the shelf's cell n - 1; docking needs one cell per
	// calibrated slot.
	let assignment = $state<CherryPickerShelfAssignment | null>(null);
	let shelfIdx: number | null = $state(null);
	let isSaving = $state(false);

	const countsMatch = $derived(assignment?.slot_cells !== null && assignment?.slot_cells !== undefined);

	async function load(): Promise<void> {
		try {
			show(await getCherryPickerShelfAssignment());
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to read the cherry picker shelf.'));
		}
	}

	function show(next: CherryPickerShelfAssignment): void {
		assignment = next;
		// with no shelf assigned, offer the default: the top front shelf
		shelfIdx = next.shelf_idx ?? next.top_shelf_idx;
	}

	async function save(action: () => Promise<CherryPickerShelfAssignment>, failure: string): Promise<void> {
		if (isSaving === true) {
			return;
		}
		isSaving = true;
		try {
			show(await action());
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : failure);
			await load();
		} finally {
			isSaving = false;
		}
	}

	function didClickAssign(): void {
		const shelf = shelfIdx;
		if (shelf === null || Number.isInteger(shelf) === false || shelf < 0) {
			postToast('error', t('Enter a shelf number from 0.'));
			return;
		}
		void save(() => assignCherryPickerShelf(shelf), t('The shelf was not assigned.'));
	}

	function didClickClear(): void {
		void save(() => clearCherryPickerShelf(), t('The shelf assignment was not cleared.'));
	}

	function slotCellsLabel(slotCells: Record<string, number>): string {
		return Object.entries(slotCells)
			.map(([slot, cell]) => `${slot} → ${cell}`)
			.join(', ');
	}

	onMount(() => {
		void load();
	});
</script>

<h3 class="heading">{t('Shelf assignment')}</h3>

{#if assignment?.enabled === false}
	<p>{t('The cherry picker is not enabled on this robot.')}</p>
{:else if assignment !== null}
	<p class="hint">
		{t('The assigned front shelf takes docked bins only: nothing is stored in its cells.')}
		{t('By default it is the top front shelf, assigned at startup when no shelf is assigned and that shelf is free.')}
	</p>
	<div class="scroll-x">
		<table>
			<tbody>
				<tr>
					<td>{t('Assigned front shelf')}</td>
					<td>{assignment.shelf_idx ?? t('None')}</td>
				</tr>
				<tr>
					<td>{t('Top front shelf (default)')}</td>
					<td>{assignment.top_shelf_idx ?? '-'}</td>
				</tr>
				<tr>
					<td>{t('Shelf cells')}</td>
					<td>{assignment.cells.length === 0 ? '-' : assignment.cells.join(', ')}</td>
				</tr>
				<tr>
					<td>{t('Calibrated slots')}</td>
					<td>{assignment.slot_count ?? '-'}</td>
				</tr>
				<tr>
					<td>{t('Slot → cell')}</td>
					<td class:mismatch={assignment.shelf_idx !== null && countsMatch === false}>
						{#if assignment.slot_cells !== null}
							{slotCellsLabel(assignment.slot_cells)}
						{:else if assignment.shelf_idx !== null}
							{t('The shelf needs one cell per calibrated slot.')}
						{:else}
							-
						{/if}
					</td>
				</tr>
			</tbody>
		</table>
	</div>

	<div class="buttons">
		<label>
			{t('Front shelf')}
			<input type="number" min="0" step="1" bind:value={shelfIdx} />
		</label>
		<button type="button" onclick={didClickAssign} disabled={isSaving}>{t('Assign Shelf')}</button>
		<button type="button" onclick={didClickClear} disabled={isSaving || assignment.shelf_idx === null}
			>{t('Clear Assignment')}</button
		>
	</div>
{/if}

<style>
	/* set apart from the shelf calibration section above it */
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
		align-items: center;
		margin: 0.5em 0 1.5em;
	}

	.buttons input[type='number'] {
		width: 5em;
	}

	/* the shelf and the cherry picker disagree on how many slots there are */
	.mismatch {
		color: #b91c1c;
	}
</style>

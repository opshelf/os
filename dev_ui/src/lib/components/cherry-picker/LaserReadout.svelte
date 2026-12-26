<script lang="ts">
	import { onMount } from 'svelte';
	import { getCherryPickerLaser, type CherryPickerLaser } from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource } from '$lib/toasts';

	// The cherry picker laser's distance, read twice a second. `paused` stops the reads while
	// this page runs a motion: the server would only answer busy.
	let { paused = false }: { paused?: boolean } = $props();

	const POLL_INTERVAL_MS = 500;

	let laser = $state<CherryPickerLaser | null>(null);
	// The read repeats, so a failing one is one condition, not a toast per tick.
	const pollState = createToastSource('error');

	const label = $derived.by(() => {
		if (laser === null) {
			return '-';
		}
		if (laser.fitted === false) {
			return t('Off in config');
		}
		if (laser.busy === true) {
			return t('Busy: a motion is running');
		}
		if (laser.connected === false) {
			return t('Not answering');
		}
		if (laser.in_range === false || laser.distance_mm === null) {
			return t('Nothing in range');
		}
		return `${laser.distance_mm.toFixed(2)} mm`;
	});

	onMount(() => {
		let isActive = true;
		let timer: ReturnType<typeof setTimeout> | null = null;

		async function poll(): Promise<void> {
			if (paused === false) {
				try {
					laser = await getCherryPickerLaser();
					pollState.report('');
				} catch (err) {
					pollState.report(err instanceof Error ? err.message : t('Failed to read the cherry picker laser.'));
				}
			}
			if (isActive === true) {
				timer = setTimeout(poll, POLL_INTERVAL_MS);
			}
		}

		void poll();
		return () => {
			isActive = false;
			if (timer !== null) {
				clearTimeout(timer);
			}
			pollState.release();
		};
	});
</script>

<div class="scroll-x readout" aria-live="off">
	<table>
		<tbody>
			<tr>
				<td>{t('Laser reading')}</td>
				<td class:muted={laser?.connected !== true || laser.in_range !== true}>{label}</td>
			</tr>
		</tbody>
	</table>
</div>

<style>
	.readout {
		margin: 0 0 1em;
	}

	.muted {
		color: #777;
	}
</style>

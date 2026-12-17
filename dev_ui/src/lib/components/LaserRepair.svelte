<script lang="ts">
	import { repairLaser } from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	type Props = {
		disabled?: boolean;
	};

	let { disabled = false }: Props = $props();

	let isRepairing = $state(false);
	let needsPowerCycle = $state(false);

	async function didClickRepair(): Promise<void> {
		isRepairing = true;

		try {
			const result = await repairLaser();
			needsPowerCycle = result.needs_power_cycle;

			if (needsPowerCycle === false) {
				postToast('status', t('The laser connection is working.'));
			}
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The laser repair failed.'));
		} finally {
			isRepairing = false;
		}
	}
</script>

<section class="laser-repair" id="laser">
	<p>{t('If the laser did not start, repair its connection. The robot does not move.')}</p>
	<button type="button" onclick={didClickRepair} disabled={disabled === true || isRepairing === true}>
		{t('REPAIR LASER CONNECTION')}
	</button>
	{#if needsPowerCycle === true}
		<p class="power-cycle" role="status">
			{t('Laser setting saved. Turn the robot off for 10 seconds, then back on to finish.')}
		</p>
	{/if}
</section>

<style>
	.laser-repair {
		margin-top: 1.5em;
	}

	.power-cycle {
		padding: 1em;
		border: 2px solid black;
	}
</style>

<script lang="ts">
	import { connectRemoteStop, pressRemoteStop } from '$lib/remote-stop';
	import { robotStatus } from '$lib/stores';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// A software stop for a supervisor away from the machine; it never replaces the physical
	// emergency stop or a person at the machine. One press, no confirmation, never disabled:
	// a repeat is harmless and also stops a reset home already moving.
	let { isReady }: { isReady: boolean } = $props();

	const isStoppedRemotely = $derived(
		$robotStatus?.is_emergency_stopped === true && $robotStatus?.emergency_stop_code === 'remote_stop'
	);

	$effect(() => {
		if (isReady === false) {
			return;
		}
		return connectRemoteStop();
	});

	async function didPress(): Promise<void> {
		try {
			await pressRemoteStop();
		} catch (err) {
			postToast(
				'error',
				err instanceof Error && err.message !== ''
					? err.message
					: t('The remote stop did not reach the robot. Use the emergency stop at the machine.')
			);
		}
	}

	// Pointer presses fire on the way down; keyboard activation arrives as a click with detail 0.
	function didClick(event: MouseEvent): void {
		if (event.detail === 0) {
			void didPress();
		}
	}
</script>

<div class="remote-stop">
	<button
		type="button"
		class="remote-stop-button"
		onpointerdown={(event) => {
			if (event.button === 0) {
				void didPress();
			}
		}}
		onclick={didClick}
	>
		{t('Remote stop')}
	</button>
	{#if isStoppedRemotely}
		<span class="remote-stop-state">{t('Stopped remotely. Reset the robot to continue.')}</span>
	{/if}
</div>

<style>
	.remote-stop {
		position: fixed;
		left: var(--page-margin);
		bottom: var(--page-margin);
		/* above the connection overlay and the toasts: the stop must stay reachable */
		z-index: 1002;
		display: flex;
		align-items: center;
		gap: 1em;
		pointer-events: none;
	}

	.remote-stop-button {
		pointer-events: auto;
		padding: 0.9em 1.4em;
		border: 2px solid #7a0000;
		background-color: #c40000;
		color: white;
		touch-action: manipulation;
	}

	.remote-stop-state {
		padding: 0.5em;
		border: 2px solid #c40000;
		background-color: white;
		color: #c40000;
		text-transform: uppercase;
	}

	:global(main) {
		padding-bottom: 5em;
	}
</style>

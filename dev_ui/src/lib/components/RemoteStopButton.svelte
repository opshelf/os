<script lang="ts">
	import { connectRemoteStop, isRemoteStopConnected, pressRemoteStop } from '$lib/remote-stop';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	// A software stop for a supervisor away from the machine; it never replaces the physical
	// emergency stop or a person at the machine. One press, no confirmation; disabled only while
	// its socket is down. A repeat is harmless and also stops a reset home already moving.
	let { isReady }: { isReady: boolean } = $props();

	$effect(() => {
		if (isReady === false) {
			return;
		}
		return connectRemoteStop();
	});

	async function didPress(): Promise<void> {
		try {
			await pressRemoteStop();
			postToast('status', t('Motors stopped.'));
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

<button
	type="button"
	class="remote-stop"
	disabled={$isRemoteStopConnected === false}
	onpointerdown={(event) => {
		if (event.button === 0 && $isRemoteStopConnected === true) {
			void didPress();
		}
	}}
	onclick={didClick}
>
	{t('Remote stop')}
</button>

<style>
	/* styled like an error toast */
	.remote-stop {
		position: fixed;
		left: var(--page-margin);
		bottom: var(--page-margin);
		/* above the connection overlay and the toasts: the stop must stay reachable */
		z-index: 1002;
		border: none;
		background-color: #c40000;
		color: white;
		touch-action: manipulation;
	}

	.remote-stop:disabled {
		background-color: rgba(196, 0, 0, 0.3);
		color: white;
	}

	:global(main) {
		padding-bottom: 5em;
	}
</style>

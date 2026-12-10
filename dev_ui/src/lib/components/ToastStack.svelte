<script lang="ts">
	import { dismissToast, toasts } from '$lib/toasts';
	import { t } from '$lib/i18n.svelte';

	// Toast copy is stored in the language its source built it in; rendering translates the
	// English keys again so the header toggle restyles live toasts and backend sentences
	// from zh/errors.ts land in Chinese.

	// A drag that selects text ends in a click; keep the toast so the selection can be copied.
	function didClickToast(event: MouseEvent, id: number): void {
		const selection = window.getSelection();
		const node = event.currentTarget as Node;
		if (selection !== null && selection.isCollapsed === false && node.contains(selection.anchorNode)) {
			return;
		}
		dismissToast(id);
	}

	function didKeyToast(event: KeyboardEvent, id: number): void {
		if (event.key === 'Enter' || event.key === ' ') {
			event.preventDefault();
			dismissToast(id);
		}
	}
</script>

{#if $toasts.length > 0}
	<div class="toast-stack">
		{#each $toasts as toast (toast.id)}
			{#if toast.actions !== undefined && toast.actions.length > 0}
				<div class="toast {toast.kind} with-actions" role="status">
					{#if toast.persistent === true}
						<div class="toast-body persistent">{t(toast.message)}</div>
					{:else}
						<div
							class="toast-body"
							role="button"
							tabindex="0"
							onclick={(event) => didClickToast(event, toast.id)}
							onkeydown={(event) => didKeyToast(event, toast.id)}
						>
							{t(toast.message)}
						</div>
					{/if}
					<div class="toast-actions">
						{#each toast.actions as action (action.label)}
							<button
								type="button"
								disabled={action.disabled === true}
								onclick={() => void action.onClick()}
							>
								{t(action.label)}
							</button>
						{/each}
					</div>
				</div>
			{:else if toast.persistent === true}
				<div class="toast {toast.kind} persistent" role="status">{t(toast.message)}</div>
			{:else}
				<div
					class="toast {toast.kind}"
					role="button"
					tabindex="0"
					onclick={(event) => didClickToast(event, toast.id)}
					onkeydown={(event) => didKeyToast(event, toast.id)}
				>
					{t(toast.message)}
				</div>
			{/if}
		{/each}
	</div>
{/if}

<style>
	.toast-stack {
		position: fixed;
		right: 1.5em;
		bottom: var(--toast-bottom);
		z-index: 1001;
		display: flex;
		flex-direction: column;
		gap: 1.5em;
	}

	/* narrow screens: the stack starts 1.5em right of the STOP button, so toasts never cover it */
	@media (max-width: 640px) {
		.toast-stack {
			position-anchor: --remote-stop;
			left: calc(anchor(right) + 1.5em);
		}
	}

	.toast {
		width: 320px;
		max-width: 100%;
		padding: 1em;
		border: none;
		color: white;
		text-align: left;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		text-transform: uppercase;
		box-shadow: 4px 4px 0 rgba(0, 0, 0, 0.25);
		cursor: pointer;
		/* buttons are unselectable app-wide; a toast's text is meant to be copied */
		-webkit-user-select: text;
		user-select: text;
	}


	/* nothing to dismiss: it leaves once the condition is over */
	.toast.persistent,
	.toast-body.persistent {
		cursor: default;
	}

	.toast-actions {
		display: flex;
		flex-wrap: wrap;
		gap: 0.75em;
		margin-top: 1em;
	}

	.toast.with-actions {
		white-space: normal;
		cursor: default;
	}

	.toast-body {
		cursor: pointer;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
	}

	.toast-actions button {
		margin-top: 0;
		border-color: white;
		background-color: transparent;
		box-shadow: 4px 4px 0 rgba(255, 255, 255, 0.35);
		color: white;
	}

	.toast.error {
		background-color: #c40000;
	}

	.toast.status {
		background-color: oklch(0.5318 0.2399 256.98999);
	}
</style>

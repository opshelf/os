<script lang="ts">
	import { untrack } from 'svelte';
	import { t } from '$lib/i18n.svelte';
	import { interpolate, type Params } from '$lib/i18n/messages';
	import { postToast } from '$lib/toasts';

	// One-off error announcement (mirrors StatusMessage): posts an error toast that stays until
	// dismissed, without registering a live condition that resurrects on the 60s ack timer or
	// suppresses a repeat failure on retry. Ongoing polled/streamed faults use createToastSource
	// directly. Pass the English template and params so the event key stays in English; translate
	// untracked so a language change cannot rerun this effect.
	type Props = {
		message: string;
		params?: Params;
	};

	let { message, params }: Props = $props();

	$effect(() => {
		if (message.trim() === '') {
			return;
		}

		postToast(
			'error',
			untrack(() => t(message, params)),
			undefined,
			interpolate(message, params)
		);
	});
</script>

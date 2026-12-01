<script lang="ts">
	import { untrack } from 'svelte';
	import { t } from '$lib/i18n.svelte';
	import { interpolate, type Params } from '$lib/i18n/messages';
	import { postToast } from '$lib/toasts';

	// Pass the English template and its params: the toast key is the English text, so a
	// language toggle re-renders the same toast instead of posting a second one. The text is
	// translated untracked so a toggle never reruns this effect and re-posts an expired toast.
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
			'status',
			untrack(() => t(message, params)),
			undefined,
			interpolate(message, params)
		);
	});
</script>

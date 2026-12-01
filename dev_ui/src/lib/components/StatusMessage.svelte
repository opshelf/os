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

	// String params are English enum tokens (cell status); a value without a zh entry stays as is.
	function localizedParams(values: Params | undefined): Params | undefined {
		if (values === undefined) {
			return undefined;
		}

		return Object.fromEntries(
			Object.entries(values).map(([key, value]) => [key, typeof value === 'string' ? t(value) : value])
		);
	}

	$effect(() => {
		if (message.trim() === '') {
			return;
		}

		postToast(
			'status',
			untrack(() => t(message, localizedParams(params))),
			undefined,
			interpolate(message, params)
		);
	});
</script>

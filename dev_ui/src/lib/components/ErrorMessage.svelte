<script lang="ts">
	import { untrack } from 'svelte';
	import { t } from '$lib/i18n.svelte';
	import { interpolate, type Params } from '$lib/i18n/messages';
	import { createToastSource } from '$lib/toasts';

	// Pass the English template and its params to key the condition on English: a language
	// toggle then cannot look like a new fault and revive a dismissed toast. The text is
	// translated untracked so a toggle never reruns this effect.
	type Props = {
		message: string;
		params?: Params;
	};

	let { message, params }: Props = $props();

	// This component states what it currently observes, it does not announce it: the
	// queue decides visibility, so remounting on navigation does not re-toast a fault
	// the technician already dismissed.
	const source = createToastSource('error');

	$effect(() => {
		source.report(
			untrack(() => t(message, params)),
			{ key: interpolate(message, params) }
		);
	});

	$effect(() => () => source.release());
</script>

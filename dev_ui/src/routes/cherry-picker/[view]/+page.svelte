<script lang="ts">
	import { error } from '@sveltejs/kit';
	import { page } from '$app/state';
	import MotorsTab from '$lib/components/cherry-picker/MotorsTab.svelte';
	import { t } from '$lib/i18n.svelte';
	import { devicePath } from '$lib/nav';

	type CherryPickerView = 'motors';

	const views: Record<string, CherryPickerView> = {
		motors: 'motors'
	};

	const selectedView = $derived.by(() => {
		const viewParam = page.params.view;
		const view = viewParam ? views[viewParam] : undefined;

		if (view === undefined) {
			error(404, t('Cherry picker tab not found.'));
		}

		return view;
	});

	function tabHref(path: string): string {
		return `${devicePath(path)}${page.url.search}`;
	}
</script>

<svelte:head>
	<title>{t('Cherry picker • Openshelf')}</title>
</svelte:head>

<div class="toggle-group">
	<a class:selected={selectedView === 'motors'} href={tabHref('/cherry-picker/motors')}>{t('motors')}</a>
</div>

{#if selectedView === 'motors'}
	<MotorsTab />
{/if}

<style>
	.toggle-group {
		display: inline-flex;
		margin-bottom: 1.5em;
		gap: 1em;
		align-items: center;
	}

	.toggle-group a {
		border: 2px solid black;
		background: #fff;
		cursor: pointer;
		margin: 0;
		color: black;
		text-decoration: none;
	}

	.toggle-group a.selected {
		background: black;
		color: #fff;
	}
</style>

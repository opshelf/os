<script lang="ts">
	import { error } from '@sveltejs/kit';
	import { page } from '$app/state';
	import LaserCalibrationTab from '$lib/components/cherry-picker/LaserCalibrationTab.svelte';
	import MotorsTab from '$lib/components/cherry-picker/MotorsTab.svelte';
	import RacksTab from '$lib/components/cherry-picker/RacksTab.svelte';
	import ShelfCalibrationTab from '$lib/components/cherry-picker/ShelfCalibrationTab.svelte';
	import SlotsTab from '$lib/components/cherry-picker/SlotsTab.svelte';
	import TestsTab from '$lib/components/cherry-picker/TestsTab.svelte';
	import { t } from '$lib/i18n.svelte';
	import { devicePath } from '$lib/nav';

	type CherryPickerView = 'motors' | 'laser-calibration' | 'shelf-calibration' | 'slots' | 'racks' | 'tests';

	const views: Record<string, CherryPickerView> = {
		motors: 'motors',
		'laser-calibration': 'laser-calibration',
		'shelf-calibration': 'shelf-calibration',
		slots: 'slots',
		racks: 'racks',
		tests: 'tests'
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
	<a class:selected={selectedView === 'laser-calibration'} href={tabHref('/cherry-picker/laser-calibration')}
		>{t('laser calibration')}</a
	>
	<a class:selected={selectedView === 'shelf-calibration'} href={tabHref('/cherry-picker/shelf-calibration')}
		>{t('shelf calibration')}</a
	>
	<a class:selected={selectedView === 'slots'} href={tabHref('/cherry-picker/slots')}>{t('slots')}</a>
	<a class:selected={selectedView === 'racks'} href={tabHref('/cherry-picker/racks')}>{t('racks')}</a>
	<a class:selected={selectedView === 'tests'} href={tabHref('/cherry-picker/tests')}>{t('tests')}</a>
</div>

{#if selectedView === 'motors'}
	<MotorsTab />
{:else if selectedView === 'laser-calibration'}
	<LaserCalibrationTab />
{:else if selectedView === 'shelf-calibration'}
	<ShelfCalibrationTab />
{:else if selectedView === 'slots'}
	<SlotsTab />
{:else if selectedView === 'racks'}
	<RacksTab />
{:else if selectedView === 'tests'}
	<TestsTab />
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

<script lang="ts">
	import { page } from '$app/state';
	import MotorsTab from '$lib/components/cherry-picker/MotorsTab.svelte';
	import { t } from '$lib/i18n.svelte';
	import { devicePath } from '$lib/nav';

	function tabHref(path: string): string {
		return `${devicePath(path)}${page.url.search}`;
	}
</script>

<svelte:head>
	<title>{t('Cherry picker • Openshelf')}</title>
</svelte:head>

<div class="toggle-group">
	<a class:selected={true} href={tabHref('/cherry-picker/motors')}>{t('motors')}</a>
	<a href={tabHref('/cherry-picker/laser-calibration')}>{t('laser calibration')}</a>
	<a href={tabHref('/cherry-picker/shelf-calibration')}>{t('shelf calibration')}</a>
	<a href={tabHref('/cherry-picker/slots')}>{t('slots')}</a>
	<a href={tabHref('/cherry-picker/racks')}>{t('racks')}</a>
	<a href={tabHref('/cherry-picker/tests')}>{t('tests')}</a>
</div>

<MotorsTab />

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

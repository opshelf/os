<script lang="ts">
	import CalibrationPage from '$lib/components/calibration/CalibrationPage.svelte';
	import { t } from '$lib/i18n.svelte';
</script>

<svelte:head>
	<title>{t('Storage • Openshelf')}</title>
</svelte:head>

<CalibrationPage selectedView="layout" />

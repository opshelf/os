<script lang="ts">
	import { browser } from '$app/environment';
	import {
		getScaleCalibrationStatus,
		getScaleCalibrationParams,
		setScaleCalibrationParams,
		calibrateScaleZero,
		calibrateScaleWeight,
		tareScale,
		type ScaleCalibrationStatus,
		type ScaleCalibrationParams
	} from '$lib/api';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { robotStatus } from '$lib';
	import { errorText, t } from '$lib/i18n.svelte';

	type ScaleView = 'status' | 'calibration';
	type ScaleStatus = {
		available?: boolean;
		weight_grams?: number | null;
		stable?: boolean;
		valid?: boolean;
		overload?: boolean;
		zero?: boolean;
		occupied?: boolean;
		decimal_position?: number | null;
		updated_at?: string | null;
		error?: string | null;
		error_code?: string | null;
	};

	let { selectedView }: { selectedView: ScaleView } = $props();

	const scaleStatus = $derived.by((): ScaleStatus | null => {
		const scale = $robotStatus?.robot_status?.scale;
		if (!scale || typeof scale !== 'object') {
			return null;
		}

		return scale as ScaleStatus;
	});

	let calibrationStatus = $state<ScaleCalibrationStatus | null>(null);
	let calibrationParams = $state<ScaleCalibrationParams | null>(null);
	let calibrationError = $state('');
	let message = $state('');

	let isLoading = $state(true);
	let isRefreshing = $state(false);
	let isCalibrating = $state(false);
	let isSavingParams = $state(false);
	let isTaring = $state(false);

	let fullScale = $state(6000);
	let calibrationWeight = $state(500);
	let precision = $state(1);
	// Division step code the module stores in register 30: 0 is a step of 1, 1 of 2, 2 of 5.
	let division = $state(0);


	async function fetchCalibrationStatus(): Promise<void> {
		try {
			calibrationStatus = await getScaleCalibrationStatus();
			calibrationError = '';
		} catch (err) {
			calibrationError = err instanceof Error ? err.message : t('Failed to read calibration status.');
		}
	}

	async function fetchCalibrationParams(): Promise<void> {
		try {
			calibrationParams = await getScaleCalibrationParams();
			calibrationError = '';
			if (calibrationParams !== null) {
				fullScale = calibrationParams.full_scale;
				calibrationWeight = calibrationParams.calibration_weight;
				precision = calibrationParams.precision;
				division = calibrationParams.division;
			}
		} catch (err) {
			calibrationError = err instanceof Error ? err.message : t('Failed to read calibration params.');
		}
	}

	async function didClickSaveParams(): Promise<void> {
		isSavingParams = true;
		calibrationError = '';
		message = '';

		try {
			const result = await setScaleCalibrationParams(
				fullScale,
				calibrationWeight,
				precision,
				division
			);
			if (result.success === true) {
				message = t('Calibration parameters saved.');
				await fetchCalibrationParams();
			} else {
				calibrationError = t('Failed to save calibration parameters.');
			}
		} catch (err) {
			calibrationError =
				err instanceof Error ? err.message : t('Failed to save calibration parameters.');
		} finally {
			isSavingParams = false;
		}
	}

	async function didClickCalibrateZero(): Promise<void> {
		isCalibrating = true;
		calibrationError = '';
		message = '';

		try {
			const result = await calibrateScaleZero();
			if (result.success === true) {
				message = t('Zero calibration successful.');
			} else {
				calibrationError = errorText(result.code, result.error ?? 'Zero calibration failed.');
			}
			await fetchCalibrationStatus();
		} catch (err) {
			calibrationError = err instanceof Error ? err.message : t('Failed to calibrate zero.');
		} finally {
			isCalibrating = false;
		}
	}

	async function didClickCalibrateWeight(): Promise<void> {
		isCalibrating = true;
		calibrationError = '';
		message = '';

		try {
			const result = await calibrateScaleWeight();
			if (result.success === true) {
				message = t('Weight calibration successful.');
			} else {
				calibrationError = errorText(result.code, result.error ?? 'Weight calibration failed.');
			}
			await fetchCalibrationStatus();
		} catch (err) {
			calibrationError = err instanceof Error ? err.message : t('Failed to calibrate weight.');
		} finally {
			isCalibrating = false;
		}
	}

	async function didClickTare(): Promise<void> {
		isTaring = true;
		calibrationError = '';
		message = '';

		try {
			const result = await tareScale();
			if (result.success === true) {
				message = t('Tare successful.');
			} else {
				calibrationError = t('Tare failed.');
			}
		} catch (err) {
			calibrationError = err instanceof Error ? err.message : t('Failed to tare.');
		} finally {
			isTaring = false;
		}
	}

	async function didClickRefresh(): Promise<void> {
		isRefreshing = true;
		calibrationError = '';

		try {
			await fetchCalibrationStatus();
			await fetchCalibrationParams();
		} finally {
			isRefreshing = false;
		}
	}

	function formatWeight(grams: number): string {
		return grams.toFixed(1);
	}

	function formatBoolean(value: boolean | undefined): string {
		if (value === true) {
			return t('yes');
		}

		if (value === false) {
			return t('no');
		}

		return t('unknown');
	}

	function formatHex(value: number): string {
		return '0x' + value.toString(16).toUpperCase().padStart(4, '0');
	}

	async function loadSelectedView(view: ScaleView): Promise<void> {
		isLoading = true;
		message = '';

		try {
			if (view === 'calibration') {
				await fetchCalibrationStatus();
				await fetchCalibrationParams();
			}
		} finally {
			isLoading = false;
		}
	}

	$effect(() => {
		if (browser === false) {
			return;
		}

		void loadSelectedView(selectedView);
	});
</script>

{#if isLoading === true}
	<p>{t('loading scale data...')}</p>
{:else if selectedView === 'status'}
	<div class="scroll-x" style="margin-bottom: 1.5em">
		<table>
			<thead>
				<tr>
					<th colspan="2">{t('scale reading')}</th>
				</tr>
			</thead>
			<tbody>
				{#if scaleStatus !== null}
					<tr><td>{t('weight')}</td><td>{typeof scaleStatus.weight_grams === 'number' ? `${formatWeight(scaleStatus.weight_grams)} g` : '-'}</td></tr>
					<tr><td>{t('io box occupied')}</td><td class:status-error={scaleStatus.occupied === true} class:status-ok={scaleStatus.occupied === false}>{formatBoolean(scaleStatus.occupied)}</td></tr>
					<tr><td>{t('available')}</td><td class:status-ok={scaleStatus.available === true} class:status-error={scaleStatus.available === false}>{formatBoolean(scaleStatus.available)}</td></tr>
					<tr><td>{t('stable')}</td><td class:status-ok={scaleStatus.stable === true} class:status-error={scaleStatus.stable === false}>{formatBoolean(scaleStatus.stable)}</td></tr>
					<tr><td>{t('valid')}</td><td class:status-ok={scaleStatus.valid === true} class:status-error={scaleStatus.valid === false}>{formatBoolean(scaleStatus.valid)}</td></tr>
					<tr><td>{t('zero')}</td><td>{formatBoolean(scaleStatus.zero)}</td></tr>
					<tr><td>{t('overload')}</td><td class:status-error={scaleStatus.overload === true}>{formatBoolean(scaleStatus.overload)}</td></tr>
					<tr><td>{t('decimal position')}</td><td>{scaleStatus.decimal_position ?? '-'}</td></tr>
					<tr><td>{t('updated at')}</td><td>{scaleStatus.updated_at ?? '-'}</td></tr>
					{#if scaleStatus.error}
						<tr><td>{t('error')}</td><td>{errorText(scaleStatus.error_code ?? undefined, scaleStatus.error)}</td></tr>
					{/if}
				{:else}
					<tr><td colspan="2">{t('waiting for scale status...')}</td></tr>
				{/if}
			</tbody>
		</table>
	</div>

	<div class="action-buttons">
		<button type="button" onclick={didClickTare} disabled={isTaring === true}>{t('tare')}</button>
	</div>

	{#if message !== ''}
		<StatusMessage {message} />
	{/if}

	{#if calibrationError !== ''}
		<ErrorMessage message={calibrationError} />
	{/if}
{:else}
	<div class="scroll-x" style="margin-bottom: 1.5em">
		<table>
			<thead><tr><th colspan="2">{t('calibration status')}</th></tr></thead>
			<tbody>
				{#if calibrationStatus !== null}
					<tr><td>{t('zero calibrated')}</td><td class:status-ok={calibrationStatus.zero_ok === true} class:status-error={calibrationStatus.zero_ok === false}>{calibrationStatus.zero_ok ? t('yes') : t('no')}</td></tr>
					<tr><td>{t('weight calibrated')}</td><td class:status-ok={calibrationStatus.weight_ok === true} class:status-error={calibrationStatus.weight_ok === false}>{calibrationStatus.weight_ok ? t('yes') : t('no')}</td></tr>
					<tr><td>{t('raw status')}</td><td>{formatHex(calibrationStatus.raw)}</td></tr>
				{:else if calibrationError === ''}
					<tr><td colspan="2">{t('loading...')}</td></tr>
				{/if}
			</tbody>
			<thead><tr><th colspan="2">{t('calibration parameters')}</th></tr></thead>
			<tbody>
				<tr><td>{t('full scale (g)')}</td><td><input type="number" bind:value={fullScale} min="1" max="100000" /></td></tr>
				<tr><td>{t('calibration weight (g)')}</td><td><input type="number" bind:value={calibrationWeight} min="1" max="100000" /></td></tr>
				<tr><td>{t('precision (0-3)')}</td><td><input type="number" bind:value={precision} min="0" max="3" /></td></tr>
				<tr><td>{t('division')}</td><td><select bind:value={division}><option value={0}>1</option><option value={1}>2</option><option value={2}>5</option></select></td></tr>
			</tbody>
		</table>
	</div>

	<div class="action-buttons">
		<button type="button" onclick={didClickRefresh} disabled={isRefreshing === true || isCalibrating === true || isSavingParams === true}>{t('refresh')}</button>
		<button type="button" onclick={didClickSaveParams} disabled={isSavingParams === true || isCalibrating === true}>{t('save params')}</button>
	</div>

	<div class="calibration-buttons">
		<button type="button" class="calibrate-button" onclick={didClickCalibrateZero} disabled={isCalibrating === true || isSavingParams === true}>{t('1. calibrate zero (empty scale)')}</button>
		<button type="button" class="calibrate-button" onclick={didClickCalibrateWeight} disabled={isCalibrating === true || isSavingParams === true}>{t('2. calibrate weight (place {weight}g)', { weight: calibrationWeight })}</button>
	</div>

	{#if message !== ''}
		<StatusMessage {message} />
	{/if}

	{#if calibrationError !== ''}
		<ErrorMessage message={calibrationError} />
	{/if}
{/if}

<style>
	input[type='number'] {
		width: 8em;
		padding: 4px;
		border: 1px solid black;
		font-family: inherit;
	}

	.action-buttons {
		display: flex;
		gap: 1em;
		margin-bottom: 1.5em;
	}

	.calibration-buttons {
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		gap: 1.5em;
	}
</style>

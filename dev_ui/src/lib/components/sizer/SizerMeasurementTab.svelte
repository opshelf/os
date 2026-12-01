<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import { measureSizer, type SizerMeasurement } from '$lib/api';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { errorText, t } from '$lib/i18n.svelte';

	let measurement: SizerMeasurement | null = $state(null);
	let measurementError = $state('');
	let message = $state('');
	let isMeasuring = $state(false);

	async function didClickMeasure(): Promise<void> {
		isMeasuring = true;
		measurementError = '';
		message = '';

		try {
			const result = await measureSizer();
			measurement = result.measurement;
			message = result.success === true ? t('Measurement complete.') : '';
		} catch (err) {
			measurementError = err instanceof Error ? err.message : t('Failed to measure.');
		} finally {
			isMeasuring = false;
		}
	}

	function formatOptionalNumber(value: number | null, digits = 2): string {
		return value === null ? '-' : value.toFixed(digits);
	}

	onMount(function () {
		if (browser === false) {
			return;
		}

		didClickMeasure();
	});
</script>


{#if measurement !== null}
	<div class="scroll-x" style="margin-bottom: 1.5em">
		<table>
			<thead>
				<tr>
					<th colspan="2">{t('measurement data')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<td>{t('detected')}</td>
					<td class:status-ok={measurement.detected === true} class:status-error={measurement.detected === false}>
						{measurement.detected ? t('yes') : t('no')}
					</td>
				</tr>
				<tr>
					<td>{t('mode')}</td>
					<td>{measurement.mode}</td>
				</tr>
				<tr>
					<td>{t('dimensions')}</td>
					<td>
						{#if measurement.dimensions_mm !== null}
							{measurement.dimensions_mm.width.toFixed(2)}w × {measurement.dimensions_mm.height.toFixed(2)}h × {formatOptionalNumber(measurement.dimensions_mm.length)}l mm
						{:else}
							-
						{/if}
					</td>
				</tr>
				<tr>
					<td>{t('bounding box')}</td>
					<td>{measurement.width_px ?? '-'}w × {measurement.height_px ?? '-'}h px</td>
				</tr>
				<tr>
					<td>{t('center')}</td>
					<td>{formatOptionalNumber(measurement.center_x, 1)}, {formatOptionalNumber(measurement.center_y, 1)}</td>
				</tr>
				<tr>
					<td>{t('frame')}</td>
					<td>{measurement.frame_width} × {measurement.frame_height} px</td>
				</tr>
				<tr>
					<td>{t('depth')}</td>
					<td>{formatOptionalNumber(measurement.depth_mm)} mm</td>
				</tr>
				<tr>
					<td>{t('depth delta')}</td>
					<td>{formatOptionalNumber(measurement.depth_delta_mm)} mm</td>
				</tr>
				<tr>
					<td>{t('sensor')}</td>
					<td>{measurement.sensor_index ?? '-'} / {t('channel')} {measurement.sensor_channel ?? '-'}</td>
				</tr>
				<tr>
					<td>{t('duration')}</td>
					<td>{measurement.duration_ms} ms</td>
				</tr>
				<tr>
					<td>{t('timestamp')}</td>
					<td>{measurement.timestamp}</td>
				</tr>
				<tr>
					<td>{t('warnings')}</td>
					<td>{measurement.calibration_warnings.length > 0 ? measurement.calibration_warnings.join(', ') : '-'}</td>
				</tr>
			</tbody>
		</table>
	</div>

	<div class="scroll-x" style="margin-bottom: 1.5em">
		<table>
			<thead>
				<tr>
					<th colspan="5">{t('tof readings')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<th>{t('sensor')}</th>
					<th>{t('channel')}</th>
					<th>{t('depth')}</th>
					<th>{t('delta')}</th>
					<th>{t('error')}</th>
				</tr>
				{#each measurement.tof_readings as reading}
					<tr>
						<td>{reading.sensor_index}</td>
						<td>{reading.sensor_channel}</td>
						<td>{formatOptionalNumber(reading.depth_mm)} mm</td>
						<td>{formatOptionalNumber(reading.depth_delta_mm)} mm</td>
						<td>{reading.error ? errorText(reading.error_code ?? undefined, reading.error) : '-'}</td>
					</tr>
				{:else}
					<tr>
						<td colspan="5">-</td>
					</tr>
				{/each}
			</tbody>
		</table>
	</div>
{/if}

<div class="action-buttons">
	<button type="button" onclick={didClickMeasure} disabled={isMeasuring === true}>{t('MEASURE')}</button>
</div>

{#if message !== ''}
	<StatusMessage {message} />
{/if}

{#if measurementError !== ''}
	<ErrorMessage message={measurementError} />
{/if}

<style>
	.action-buttons {
		display: flex;
		gap: 1em;
		margin-bottom: 1.5em;
	}
</style>

<script lang="ts">
	import { onMount } from 'svelte';
	import {
		getFridge,
		setFridgeSetting,
		setFridgeSwitch,
		type FridgeReading,
		type FridgeSwitch
	} from '$lib/api';
	import { errorText, t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	type Setting = { name: string; label: string; kind: 'temp' | 'min' | 'h'; options?: string[] };

	const POLL_MS = 3000;

	const switches: { name: FridgeSwitch; label: string; isOn: (reading: FridgeReading) => boolean }[] = [
		{ name: 'power', label: 'power', isOn: (reading) => reading.power },
		{ name: 'light', label: 'light', isOn: (reading) => reading.light },
		{ name: 'defog', label: 'defog', isOn: (reading) => reading.defog },
		{ name: 'defrost', label: 'defrost', isOn: (reading) => reading.defrosting }
	];

	const editable: Setting[] = [
		{ name: 'target_temp', label: 'target', kind: 'temp' },
		{ name: 'differential', label: 'differential', kind: 'temp' },
		{ name: 'high_alarm_temp', label: 'high alarm', kind: 'temp' },
		{ name: 'low_alarm_temp', label: 'low alarm', kind: 'temp' },
		{ name: 'alarm_delay_min', label: 'alarm delay', kind: 'min' },
		{ name: 'defrost_interval_h', label: 'defrost interval', kind: 'h' },
		{ name: 'defrost_duration_min', label: 'defrost duration', kind: 'min' },
		{ name: 'defrost_end_temp', label: 'defrost end', kind: 'temp' }
	];

	const panelOnly: Setting[] = [
		{ name: 'target_min', label: 'min target', kind: 'temp' },
		{ name: 'target_max', label: 'max target', kind: 'temp' },
		{ name: 'compressor_delay_min', label: 'compressor delay', kind: 'min' },
		{ name: 'drip_time_min', label: 'drip time', kind: 'min' },
		{ name: 'fan_delay_min', label: 'fan delay', kind: 'min' },
		{
			name: 'fan_mode',
			label: 'fan mode',
			kind: 'min',
			options: ['with compressor', 'except defrost', 'with compressor and defrost', 'always']
		},
		{ name: 'defrost_type', label: 'defrost type', kind: 'min', options: ['electric', 'hot gas', 'passive'] },
		{
			name: 'defrost_display_lock',
			label: 'defrost display',
			kind: 'min',
			options: ['live', 'held']
		},
		{ name: 'cabinet_probe_offset', label: 'cabinet offset', kind: 'temp' },
		{ name: 'defrost_probe_offset', label: 'defrost offset', kind: 'temp' }
	];

	const connection = createToastSource('error');

	let isEnabled = $state<boolean | null>(null);
	let reading = $state<FridgeReading | null>(null);
	let isBusy = $state(false);
	let drafts = $state<Record<string, number | null | undefined>>({});
	// Counts changes sent, so a poll that started before one cannot put the old state back.
	let changes = 0;

	function temperature(value: number | null): string {
		return value === null ? t('probe fault') : value.toFixed(1);
	}

	function settingValue(setting: Setting): string {
		const value = reading?.settings[setting.name];

		if (value === undefined) {
			return '-';
		}
		if (setting.options !== undefined) {
			const option = setting.options[value];
			return option === undefined ? String(value) : t(option);
		}
		return setting.kind === 'temp' ? temperature(value) : `${value} ${setting.kind}`;
	}

	function onOff(value: boolean): string {
		return value === true ? t('on') : t('off');
	}

	async function refresh(): Promise<void> {
		const changesBefore = changes;

		try {
			const status = await getFridge();

			if (changesBefore !== changes) {
				return;
			}
			isEnabled = status.enabled;
			reading = status.reading;
			connection.report(status.error === null ? '' : errorText(status.error_code ?? undefined, status.error));
		} catch (err) {
			if (changesBefore === changes) {
				reading = null;
				connection.report(err instanceof Error ? err.message : t('Failed to read the fridge.'));
			}
		}
	}

	async function change(send: () => Promise<FridgeReading>): Promise<boolean> {
		isBusy = true;
		changes += 1;

		try {
			reading = await send();
			return true;
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('Failed to change the fridge.'));
			return false;
		} finally {
			changes += 1;
			isBusy = false;
		}
	}

	async function didClickSwitch(name: FridgeSwitch, on: boolean): Promise<void> {
		if (name === 'power' && on === false && confirm(t('Turn the fridge off? Its contents will warm up.')) === false) {
			return;
		}
		await change(() => setFridgeSwitch(name, on));
	}

	async function didClickSave(name: string): Promise<void> {
		const value = drafts[name];
		const limits = reading?.limits[name];

		if (limits === undefined) {
			return;
		}
		if (typeof value !== 'number' || value < limits.min || value > limits.max) {
			postToast('error', t('Enter a value from {min} to {max}.', { min: limits.min, max: limits.max }));
			return;
		}
		if ((await change(() => setFridgeSetting(name, value))) === true) {
			drafts[name] = undefined;
		}
	}

	onMount(() => {
		let timer: ReturnType<typeof setTimeout> | undefined;
		let isStopped = false;

		async function poll(): Promise<void> {
			if (document.hidden === false && isBusy === false) {
				await refresh();
			}
			if (isStopped === false && isEnabled !== false) {
				timer = setTimeout(poll, POLL_MS);
			}
		}

		void poll();

		return () => {
			isStopped = true;
			clearTimeout(timer);
			connection.release();
		};
	});
</script>

<svelte:head>
	<title>{t('Fridge • Openshelf')}</title>
</svelte:head>

{#if isEnabled === false}
	<p>{t('No fridge is configured on this machine.')}</p>
{:else if isEnabled === null}
	<p>{t('loading fridge data...')}</p>
{:else}
	<div class="scroll-x">
		<div class="columns">
			<div class="column">
				<table>
					<thead><tr><th colspan="2">{t('status')}</th></tr></thead>
					<tbody>
						<tr>
							<td>{t('cabinet probe')}</td>
							<td class:fault={reading !== null && (reading.cabinet_probe_fault || reading.high_alarm || reading.low_alarm)}>
								{reading === null ? '-' : temperature(reading.cabinet_temp)}
							</td>
						</tr>
						<tr>
							<td>{t('target')}</td>
							<td>{reading === null ? '-' : temperature(reading.settings.target_temp)}</td>
						</tr>
						<tr>
							<td>{t('cools above')}</td>
							<td>{reading === null ? '-' : temperature(reading.settings.target_temp + reading.settings.differential)}</td>
						</tr>
						<tr>
							<td>{t('defrost probe')}</td>
							<td class:fault={reading?.defrost_probe_fault === true}>
								{reading === null ? '-' : temperature(reading.defrost_probe_temp)}
							</td>
						</tr>
						<tr><td>{t('compressor')}</td><td>{reading === null ? '-' : onOff(reading.compressor)}</td></tr>
						<tr><td>{t('fan')}</td><td>{reading === null ? '-' : onOff(reading.fan)}</td></tr>
						<tr><td>{t('heater')}</td><td>{reading === null ? '-' : onOff(reading.defrost_heater)}</td></tr>
						<tr>
							<td>{t('high alarm')}</td>
							<td class:fault={reading?.high_alarm === true}>{reading === null ? '-' : onOff(reading.high_alarm)}</td>
						</tr>
						<tr>
							<td>{t('low alarm')}</td>
							<td class:fault={reading?.low_alarm === true}>{reading === null ? '-' : onOff(reading.low_alarm)}</td>
						</tr>
					</tbody>
				</table>

				<table>
					<thead><tr><th colspan="2">{t('controls')}</th></tr></thead>
					<tbody>
						{#each switches as item (item.name)}
							{@const isOn = reading !== null && item.isOn(reading)}
							<tr>
								<td>{t(item.label)}</td>
								<td>
									<button type="button" disabled={reading === null || isBusy} onclick={() => didClickSwitch(item.name, !isOn)}>
										{isOn ? t('turn off') : t('turn on')}
									</button>
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>

			<div class="column">
				<table>
					<thead><tr><th colspan="3">{t('settings')}</th></tr></thead>
					<tbody>
						{#each editable as setting (setting.name)}
							{@const limits = reading?.limits[setting.name]}
							<tr>
								<td>{t(setting.label)}</td>
								<td>{settingValue(setting)}</td>
								<td>
									<div class="edit">
										<input
											type="number"
											aria-label={t(setting.label)}
											placeholder={limits === undefined ? '' : `${limits.min}..${limits.max}`}
											min={limits?.min}
											max={limits?.max}
											step={limits?.step}
											disabled={limits === undefined || isBusy}
											bind:value={drafts[setting.name]}
										/>
										<button
											type="button"
											disabled={limits === undefined || isBusy || typeof drafts[setting.name] !== 'number'}
											onclick={() => didClickSave(setting.name)}
										>
											{t('save')}
										</button>
									</div>
								</td>
							</tr>
						{/each}
					</tbody>
				</table>

				<table>
					<thead><tr><th colspan="2">{t('panel only')}</th></tr></thead>
					<tbody>
						{#each panelOnly as setting (setting.name)}
							<tr><td>{t(setting.label)}</td><td>{settingValue(setting)}</td></tr>
						{/each}
					</tbody>
				</table>
			</div>
		</div>
	</div>
{/if}

<style>
	.columns {
		display: flex;
		flex-wrap: wrap;
		align-items: flex-start;
		gap: 1.5em;
		margin-bottom: 4em;
	}

	.column {
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		gap: 1.5em;
	}

	.fault {
		color: #c40000;
	}

	.edit {
		display: flex;
		gap: 0.75em;
	}

	input[type='number'] {
		width: 8em;
		padding: 4px;
		border: 1px solid black;
	}
</style>

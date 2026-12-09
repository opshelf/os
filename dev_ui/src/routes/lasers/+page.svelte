<script lang="ts">
	import { browser } from '$app/environment';
	import { onDestroy, onMount } from 'svelte';
	import { buildAuthenticatedUrl, createReconnectingEventSource } from '$lib';
	import { errorText, t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	type LaserComponent = 'laser' | 'laser_tray';

	type LaserReading = {
		component: LaserComponent;
		device_id: number;
		ready: boolean;
		ok: boolean;
		distance_mm: number | null;
		registers: number[];
		latency_ms: number | null;
		error: string | null;
		fault_code: string | null;
	};

	type LaserSample = {
		seq: number;
		sampled_at: string;
		reads_per_s: number | null;
		readings: LaserReading[];
	};

	// The two lasers the lb5-1 tool head can carry. The stream answers a row only for a fitted
	// laser, so a laser missing from every sample is one this config has no entry for.
	const LASERS: Record<LaserComponent, { label: string; config_path: string }> = {
		laser: { label: 'calibration laser', config_path: 'robot.tool.laser' },
		laser_tray: { label: 'tray laser', config_path: 'robot.tool.laser_tray' }
	};

	let sample = $state<LaserSample | null>(null);
	let isStreaming = $state(false);
	let eventsStream: ReturnType<typeof createReconnectingEventSource> | null = null;

	const readings = $derived(sample?.readings ?? []);

	const unfitted = $derived.by(() => {
		if (sample === null) {
			return [];
		}

		const components = new Set(sample.readings.map((reading) => reading.component));

		return (Object.keys(LASERS) as LaserComponent[]).filter(
			(component) => components.has(component) === false
		);
	});

	function laserLabel(component: LaserComponent): string {
		return t(LASERS[component]?.label ?? component);
	}

	function formatNumber(value: number | null, digits = 2): string {
		return value === null ? '-' : value.toFixed(digits);
	}

	function formatRegisters(registers: number[]): string {
		return registers.length === 0 ? '-' : registers.join(', ');
	}

	function statusText(reading: LaserReading): string {
		if (reading.ok === true) {
			return t('ok');
		}

		// The sentence arrives from the backend next to its fault code, so it localizes by code.
		return errorText(reading.fault_code ?? undefined, reading.error ?? t('The laser reading failed.'));
	}

	function didReceiveSample(event: MessageEvent<string>): void {
		try {
			sample = JSON.parse(event.data) as LaserSample;
			isStreaming = true;
		} catch {
			postToast('error', t('The laser stream sent a frame that is not JSON.'));
		}
	}

	function connectEventSource(): void {
		if (eventsStream !== null) {
			return;
		}

		const stream = createReconnectingEventSource({
			// The API base already ends in /api, so this is GET /api/robot/lasers/stream.
			path: () => buildAuthenticatedUrl('/robot/lasers/stream'),
			onOpen: () => {
				isStreaming = true;
			},
			onMessage: didReceiveSample,
			onError: () => {
				isStreaming = false;
				postToast('error', t('Lost connection to the laser stream. Reconnecting.'));
			}
		});
		eventsStream = stream;
		stream.connect();
	}

	function disconnectEventSource(): void {
		eventsStream?.close();
		eventsStream = null;
	}

	onMount(function () {
		if (browser === false) {
			return;
		}

		connectEventSource();
	});

	onDestroy(function () {
		disconnectEventSource();
	});
</script>

<svelte:head>
	<title>{t('Lasers • Openshelf')}</title>
</svelte:head>

<p class="stream-line">
	<span class:status-ok={isStreaming === true} class:status-error={isStreaming === false}>
		{isStreaming === true ? t('streaming') : t('stopped')}
	</span>
	&middot; {t('reads per second')}: {formatNumber(sample?.reads_per_s ?? null, 1)}
</p>

<div class="scroll-x">
	<table>
		<thead>
			<tr>
				<th colspan="6">{t('laser readings')}</th>
			</tr>
			<tr>
				<th>{t('laser')}</th>
				<th>{t('Modbus unit')}</th>
				<th>{t('distance mm')}</th>
				<th>{t('raw registers')}</th>
				<th>{t('last read ms')}</th>
				<th>{t('status')}</th>
			</tr>
		</thead>
		<tbody>
			{#each readings as reading}
				<tr>
					<td>{laserLabel(reading.component)}</td>
					<td>{reading.device_id}</td>
					<td>{formatNumber(reading.distance_mm)}</td>
					<td>{formatRegisters(reading.registers)}</td>
					<td>{formatNumber(reading.latency_ms, 1)}</td>
					<td class:status-ok={reading.ok === true} class:status-error={reading.ok === false}>
						{statusText(reading)}
					</td>
				</tr>
			{:else}
				<tr>
					<td colspan="6">{t('waiting for laser readings...')}</td>
				</tr>
			{/each}
		</tbody>
	</table>
</div>

{#each unfitted as component}
	<p>
		{t('{name} is not configured on this machine. The machine config has no {config_path}.', {
			name: LASERS[component].label,
			config_path: LASERS[component].config_path
		})}
	</p>
{/each}

<p class="experiment-note">{t('lb5-1 experiment page; not merged into main.')}</p>

<style>
	.stream-line {
		margin-bottom: 1.5em;
	}

	.experiment-note {
		margin-top: 1.5em;
		border-left: 4px solid black;
		padding-left: 0.5em;
	}

	.status-ok {
		color: #007a00;
	}

	.status-error {
		color: #c40000;
	}
</style>

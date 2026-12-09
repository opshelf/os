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
		ok: boolean;
		distance_mm: number | null;
		latency_ms: number | null;
		error: string | null;
		fault_code: string | null;
	};

	type LaserSample = {
		readings: LaserReading[];
	};

	// A laser the stream never mentions is one this machine has no config entry for.
	const LASERS: Record<LaserComponent, { label: string; config_path: string }> = {
		laser: { label: 'calibration laser', config_path: 'robot.tool.laser' },
		laser_tray: { label: 'tray laser', config_path: 'robot.tool.laser_tray' }
	};

	let sample = $state<LaserSample | null>(null);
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

	function format(value: number | null, digits: number): string {
		return value === null ? '-' : value.toFixed(digits);
	}

	function failureText(reading: LaserReading): string {
		// The sentence arrives from the backend next to its fault code, so it localizes by code.
		return errorText(reading.fault_code ?? undefined, reading.error ?? t('The laser reading failed.'));
	}

	function didReceiveSample(event: MessageEvent<string>): void {
		try {
			sample = JSON.parse(event.data) as LaserSample;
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
			onMessage: didReceiveSample,
			onError: () => {
				postToast('error', t('Lost connection to the laser stream. Reconnecting.'));
			}
		});
		eventsStream = stream;
		stream.connect();
	}

	onMount(function () {
		if (browser === false) {
			return;
		}

		connectEventSource();
	});

	onDestroy(function () {
		eventsStream?.close();
		eventsStream = null;
	});
</script>

<svelte:head>
	<title>{t('Lasers • Openshelf')}</title>
</svelte:head>

<table>
	<thead>
		<tr>
			<th>{t('id')}</th>
			<th>{t('distance mm')}</th>
			<th>{t('last read ms')}</th>
		</tr>
	</thead>
	<tbody>
		{#each readings as reading}
			<tr title={reading.ok === true ? undefined : failureText(reading)}>
				<td>{reading.device_id}</td>
				<td class:status-error={reading.ok === false}>{format(reading.distance_mm, 2)}</td>
				<td class:status-error={reading.ok === false}>{format(reading.latency_ms, 1)}</td>
			</tr>
		{:else}
			<tr>
				<td colspan="3">{t('waiting for laser readings...')}</td>
			</tr>
		{/each}
	</tbody>
</table>

{#each unfitted as component}
	<p>
		{t('{name} is not configured on this machine. The machine config has no {config_path}.', {
			name: t(LASERS[component].label),
			config_path: LASERS[component].config_path
		})}
	</p>
{/each}

<style>
	.status-error {
		color: #c40000;
	}
</style>

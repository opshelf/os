<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import { scanWifiNetworks, connectWifi, type WifiNetwork } from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';

	let networks: WifiNetwork[] = [];
	let ssid = '';
	let password = '';
	let selectedSsid = '';
	let selectedSecurity = '';
	let passwordInput: HTMLInputElement | null = null;

	let isScanning = false;
	let isConnecting = false;
	let error = '';
	let message = '';

	const RESCAN_DELAY_MS = 4000;
	let rescanTimer: ReturnType<typeof setTimeout> | null = null;

	async function didClickRefresh(): Promise<void> {
		isScanning = true;
		error = '';

		try {
			const result = await scanWifiNetworks();
			networks = result.networks;
			prefillFromActiveNetwork();
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to scan networks.');
		} finally {
			isScanning = false;
		}
	}

	function prefillFromActiveNetwork(): void {
		if (ssid !== '') {
			return;
		}

		const active = networks.find((network) => network.in_use === true);
		if (active === undefined) {
			return;
		}

		ssid = active.ssid;
		selectedSsid = active.ssid;
		selectedSecurity = active.security;
	}

	function isSelectedOpenNetwork(): boolean {
		return selectedSsid !== '' && ssid === selectedSsid && selectedSecurity.toLowerCase() === 'open';
	}

	function didClickUse(network: WifiNetwork): void {
		ssid = network.ssid;
		selectedSsid = network.ssid;
		selectedSecurity = network.security;
		message = '';
		error = '';

		if (passwordInput !== null) {
			passwordInput.focus();
		}
	}

	function didClickReset(): void {
		const active = networks.find((network) => network.in_use === true);
		ssid = active?.ssid ?? '';
		selectedSsid = active?.ssid ?? '';
		selectedSecurity = active?.security ?? '';
		password = '';
		error = '';
		message = '';
	}

	function didInputSsid(): void {
		if (ssid !== selectedSsid) {
			selectedSsid = '';
			selectedSecurity = '';
		}
	}

	async function didClickSave(): Promise<void> {
		if (ssid.trim() === '') {
			error = t('Enter a network name.');
			return;
		}

		if (password === '' && isSelectedOpenNetwork() === false) {
			error = t('Enter a password.');
			return;
		}

		isConnecting = true;
		error = '';
		message = '';

		try {
			const target = ssid.trim();
			await connectWifi(target, password);
			message = t('Connected to {ssid}.', { ssid: target });
			password = '';
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to connect.');
		} finally {
			isConnecting = false;
			if (rescanTimer !== null) {
				clearTimeout(rescanTimer);
			}

			rescanTimer = setTimeout(() => {
				rescanTimer = null;
				void didClickRefresh();
			}, RESCAN_DELAY_MS);
		}
	}

	onMount(function () {
		if (browser === false) {
			return;
		}

		void didClickRefresh();

		return () => {
			if (rescanTimer !== null) {
				clearTimeout(rescanTimer);
			}
		};
	});
</script>

<svelte:head>
	<title>{t('Wifi • Openshelf')}</title>
</svelte:head>

<div class="scroll-x">
	<table class="connect-table">
		<thead>
			<tr>
				<th colspan="2">{t('connect')}</th>
			</tr>
		</thead>
		<tbody>
			<tr>
				<td>{t('network')}</td>
				<td>
					<input
						type="text"
						placeholder="ssid"
						bind:value={ssid}
						disabled={isConnecting === true}
						on:input={didInputSsid}
					/>
				</td>
			</tr>
			<tr>
				<td>{t('password')}</td>
				<td>
					<input
						type="password"
						placeholder={t('password')}
						bind:value={password}
						bind:this={passwordInput}
						disabled={isConnecting === true}
					/>
				</td>
			</tr>
		</tbody>
	</table>
</div>

<div class="action-buttons">
	<button type="button" on:click={didClickSave} disabled={isConnecting === true}>
		{t('save')}
	</button>
	<button type="button" on:click={didClickReset} disabled={isConnecting === true}>
		{t('reset changes')}
	</button>
	<button type="button" on:click={didClickRefresh} disabled={isScanning === true}>
		{t('refresh')}
	</button>
</div>

{#if isConnecting === true}
	<p class="hint">{t('switching networks may briefly drop this connection; networks will refresh shortly.')}</p>
{/if}

<div class="scroll-x">
	<table class="networks-table">
		<thead>
			<tr>
				<th class="network-name">{t('network')}</th>
				<th>{t('signal')}</th>
				<th>{t('actions')}</th>
			</tr>
		</thead>
		<tbody>
			{#if networks.length === 0}
				<tr>
					<td colspan="3">{isScanning === true ? t('scanning...') : t('no networks found')}</td>
				</tr>
			{:else}
				{#each networks as network (network.ssid)}
					<tr>
						<td class="network-name">{network.ssid}</td>
						<td>{network.signal}%</td>
						<td>
							<button
								type="button"
								on:click={() => didClickUse(network)}
								disabled={network.in_use === true}
							>
								{t('connect')}
							</button>
						</td>
					</tr>
				{/each}
			{/if}
		</tbody>
	</table>
</div>

{#if message !== ''}
	<StatusMessage {message} />
{/if}

{#if error !== ''}
	<ErrorMessage message={error} />
{/if}

<style>
	.connect-table {
		margin-bottom: 1em;
	}

	.connect-table input {
		width: 16em;
	}

	.action-buttons {
		display: flex;
		gap: 1em;
		align-items: center;
		margin-bottom: 1.5em;
	}

	.action-buttons button {
		margin-top: 0;
	}

	.hint {
		margin-bottom: 1.5em;
		text-transform: uppercase;
		color: oklch(0.5318 0.2399 256.98999);
	}

	.networks-table {
		min-width: 24em;
	}

	.network-name {
		white-space: nowrap;
	}

	.networks-table button {
		margin-top: 0;
	}
</style>

<script lang="ts">
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		getPrinterConfig,
		getPrinterStatus,
		printPrinterLabel,
		setPrinterConfig,
		type LabelSymbology,
		type PrinterStatus
	} from '$lib';
	import { generateRandomBarcode } from '$lib/barcode';
	import { errorText, t } from '$lib/i18n.svelte';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';

	let status: PrinterStatus | null = null;
	let feedDots = 18;
	let itemSymbology: LabelSymbology = 'code128';
	let qrModuleDots = 4;
	let humanReadable = true;
	let printAs: LabelSymbology | 'config' = 'config';
	let code = '';
	let statusError = '';
	let configError = '';
	let printError = '';
	let message = '';
	let isLoading = true;
	let isRefreshing = false;
	let isSaving = false;
	let isPrinting = false;

	async function fetchStatus(): Promise<void> {
		try {
			status = await getPrinterStatus();
			statusError = '';
		} catch (err) {
			statusError = err instanceof Error ? err.message : t('Failed to read printer status.');
		}
	}

	function applyConfig(config: {
		feed_dots: number;
		item_symbology: LabelSymbology;
		qr_module_dots: number;
		human_readable: boolean;
	}): void {
		feedDots = config.feed_dots;
		itemSymbology = config.item_symbology;
		qrModuleDots = config.qr_module_dots;
		humanReadable = config.human_readable;
	}

	async function fetchConfig(): Promise<void> {
		try {
			const config = await getPrinterConfig();
			applyConfig(config);
			configError = '';
		} catch (err) {
			configError = err instanceof Error ? err.message : t('Failed to read printer config.');
		}
	}

	async function didClickRefresh(): Promise<void> {
		isRefreshing = true;
		await Promise.all([fetchStatus(), fetchConfig()]);
		isRefreshing = false;
	}

	async function didClickSave(): Promise<boolean> {
		if (Number.isInteger(feedDots) === false || feedDots < 0 || feedDots > 128) {
			configError = t('Feed dots must be a whole number from 0 to 128.');
			return false;
		}
		if (Number.isInteger(qrModuleDots) === false || qrModuleDots < 2 || qrModuleDots > 8) {
			configError = t('QR module dots must be a whole number from 2 to 8.');
			return false;
		}

		isSaving = true;
		configError = '';
		message = '';

		try {
			const config = await setPrinterConfig({
				feed_dots: feedDots,
				item_symbology: itemSymbology,
				qr_module_dots: qrModuleDots,
				human_readable: humanReadable
			});
			applyConfig(config);
			message = t(
				'Saved: feed {feed} dots, item labels {symbology}, QR module {qrDots} dots, text {text}.',
				{
					feed: feedDots,
					symbology: symbologyName(itemSymbology),
					qrDots: qrModuleDots,
					text: humanReadable ? t('on') : t('off')
				}
			);
			return true;
		} catch (err) {
			configError = err instanceof Error ? err.message : t('Failed to save printer config.');
			return false;
		} finally {
			isSaving = false;
		}
	}

	async function didClickPrint(): Promise<void> {
		if (code.length === 0) {
			printError = t('Enter a code to print.');
			return;
		}
		// Test prints must reflect the settings on screen, so persist them first.
		if ((await didClickSave()) === false) {
			return;
		}

		isPrinting = true;
		printError = '';
		message = '';

		try {
			const result = await printPrinterLabel(code, printAs === 'config' ? null : printAs);
			if (result.printed === false) {
				printError = t('The printer is turned off, so the label was not printed.');
			} else {
				message = t('Printed {barcode} as {symbology}.', {
					barcode: result.barcode,
					symbology: symbologyName(result.symbology)
				});
			}
		} catch (err) {
			printError = err instanceof Error ? err.message : t('Failed to print label.');
		} finally {
			isPrinting = false;
			await fetchStatus();
		}
	}

	function symbologyName(symbology: LabelSymbology): string {
		return symbology === 'qr' ? 'QR (2D)' : 'Code 128 (1D)';
	}

	function didClickGenerate(): void {
		code = generateRandomBarcode();
		printError = '';
	}

	async function initialLoad(): Promise<void> {
		isLoading = true;
		await Promise.all([fetchStatus(), fetchConfig()]);
		isLoading = false;
	}

	onMount(() => {
		if (browser === true) {
			void initialLoad();
		}
	});
</script>

<svelte:head>
	<title>{t('Printer • Openshelf')}</title>
</svelte:head>

{#if isLoading === true}
	<p>{t('loading printer data...')}</p>
{:else}
	<div class="scroll-x">
		<table>
			<thead>
				<tr>
					<th colspan="2">{t('printer status')}</th>
				</tr>
			</thead>
			<tbody>
				{#if status !== null}
					<tr>
						<td>{t('enabled')}</td>
						<td class:status-ok={status.enabled} class:status-error={!status.enabled}>
							{status.enabled ? t('yes') : t('no')}
						</td>
					</tr>
					<tr>
						<td>{t('connected')}</td>
						<td
							class:status-ok={status.connected || status.simulated}
							class:status-error={!status.connected && !status.simulated}
						>
							{status.simulated ? t('simulated') : status.connected ? t('yes') : t('no')}
						</td>
					</tr>
					<tr>
						<td>{t('healthy')}</td>
						<td class:status-ok={status.healthy} class:status-error={!status.healthy}>
							{status.healthy ? t('yes') : t('no')}
						</td>
					</tr>
					<tr>
						<td>{t('paper')}</td>
						<td
							class:status-ok={!status.paper_out && !status.paper_near_end}
							class:status-warning={status.paper_near_end && !status.paper_out}
							class:status-error={status.paper_out}
						>
							{status.paper_out
								? t('out')
								: status.paper_near_end
									? t('near end')
									: t('ok')}
						</td>
					</tr>
					<tr>
						<td>{t('cover')}</td>
						<td class:status-ok={!status.cover_open} class:status-error={status.cover_open}>
							{status.cover_open ? t('open') : t('closed')}
						</td>
					</tr>
					<tr>
						<td>{t('error')}</td>
						<td class:status-error={status.error !== null}>{status.error ? errorText(status.error_code ?? undefined, status.error) : '-'}</td>
					</tr>
				{/if}
			</tbody>

			<thead>
				<tr>
					<th colspan="2">{t('label settings')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<td><label for="feed-dots">{t('feed dots')}</label></td>
					<td>
						<input id="feed-dots" type="number" min="0" max="128" step="1" bind:value={feedDots} />
					</td>
				</tr>
				<tr>
					<td><label for="item-symbology">{t('item labels')}</label></td>
					<td>
						<select id="item-symbology" bind:value={itemSymbology}>
							<option value="code128">Code 128 (1D)</option>
							<option value="qr">QR (2D)</option>
						</select>
					</td>
				</tr>
				<tr>
					<td><label for="qr-module-dots">{t('QR module dots')}</label></td>
					<td>
						<input
							id="qr-module-dots"
							type="number"
							min="2"
							max="8"
							step="1"
							bind:value={qrModuleDots}
						/>
					</td>
				</tr>
				<tr>
					<td><label for="human-readable">{t('human-readable text')}</label></td>
					<td>
						<input id="human-readable" type="checkbox" bind:checked={humanReadable} />
					</td>
				</tr>
			</tbody>

			<thead>
				<tr>
					<th colspan="2">{t('test label')}</th>
				</tr>
			</thead>
			<tbody>
				<tr>
					<td><label for="print-code">{t('code')}</label></td>
					<td>
						<input id="print-code" type="text" bind:value={code} placeholder="012345678901" />
						<button type="button" class="inline-button" on:click={didClickGenerate}>
							{t('random')}
						</button>
					</td>
				</tr>
				<tr>
					<td><label for="print-as">{t('print as')}</label></td>
					<td>
						<select id="print-as" bind:value={printAs}>
							<option value="config">{t('same as item labels')}</option>
							<option value="code128">Code 128 (1D)</option>
							<option value="qr">QR (2D)</option>
						</select>
					</td>
				</tr>
			</tbody>
		</table>
	</div>

	<div class="action-buttons">
		<button type="button" on:click={didClickRefresh} disabled={isRefreshing}>{t('refresh')}</button>
		<button type="button" on:click={didClickSave} disabled={isSaving}>{t('save settings')}</button>
		<button type="button" on:click={didClickPrint} disabled={isPrinting || code === ''}>
			{t('print label')}
		</button>
	</div>

	{#if statusError !== ''}
		<ErrorMessage message={statusError} />
	{/if}

	{#if configError !== ''}
		<ErrorMessage message={configError} />
	{/if}

	{#if message !== ''}
		<StatusMessage {message} />
	{/if}

	{#if printError !== ''}
		<ErrorMessage message={printError} />
	{/if}
{/if}

<style>
	input,
	select {
		width: 12em;
		padding: 4px;
		border: 1px solid black;
		font-family: inherit;
	}

	select {
		width: auto;
		min-width: 12em;
	}

	input[type='checkbox'] {
		width: auto;
	}

	input[type='number'] {
		width: 6em;
	}

	.inline-button {
		margin-top: 0;
	}

	.action-buttons {
		display: flex;
		flex-wrap: wrap;
		gap: 1.5em;
		margin-top: 1.5em;
	}

	.status-ok {
		color: #007a00;
	}

	.status-warning {
		color: #9a6500;
	}

	.status-error {
		color: #c40000;
	}
</style>

<script lang="ts">
	import { onMount } from 'svelte';
	import {
		apiFetch,
		acknowledgeSafety,
		controlCabinetRelease,
		setBypassSafetyGuard,
		setBypassSafetyComponent,
		robotInit,
		robotStatus,
		type SafetyComponent
	} from '$lib';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import { t } from '$lib/i18n.svelte';
	import InitProgress from '$lib/components/InitProgress.svelte';
	import { activeVocabulary, sideIndex, sideInitial, vocabularyOfToken } from '$lib/side';
	import { postToast } from '$lib/toasts';

	const RESTART_BUTTON_RESET_MS = 15000;

	let deviceId = '';
	let deviceAlias = '';
	let operatingMode = '';
	let lanIp = '';
	let isUnlockingCabinet = false;
	let isHomingRobot = false;
	let isUpdatingSafetyOverride = false;
	let safetyOverrideError = '';
	let homeOnInit = true;
	let isLoadingHomeOnInit = true;
	let isUpdatingHomeOnInit = false;
	let homeOnInitError = '';
	type SentryReporting = { enabled: boolean; default: boolean; initialized: boolean };
	let sentryReporting: SentryReporting | null = null;
	let isUpdatingSentryReporting = false;
	let sentryReportingError = '';
	let isRestartingApi = false;
	let restartApiError = '';
	let isAcknowledgingSafety = false;
	let componentUpdating: Record<SafetyComponent, boolean> = {
		light_curtain: false,
		cabinet_doors: false
	};
	let componentErrors: Record<SafetyComponent, string> = {
		light_curtain: '',
		cabinet_doors: ''
	};

	const safetyComponents: { key: SafetyComponent; label: string }[] = [
		{ key: 'light_curtain', label: 'bypass light curtain' },
		{ key: 'cabinet_doors', label: 'bypass cabinet sensors' }
	];

	function getLightCurtainBlocked(): unknown {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return undefined;
		}
		const sources = (safety as Record<string, unknown>).sources;
		if (!sources || typeof sources !== 'object') {
			return undefined;
		}
		const lightCurtain = (sources as Record<string, unknown>).light_curtain;
		if (!lightCurtain || typeof lightCurtain !== 'object') {
			return undefined;
		}
		return (lightCurtain as Record<string, unknown>).blocked;
	}

	function getIoBoxOccupied(): boolean {
		const scale = $robotStatus?.robot_status?.scale;
		if (!scale || typeof scale !== 'object') {
			return false;
		}
		return (scale as Record<string, unknown>).occupied === true;
	}

	function getCabinetStatus(): 'closed' | 'opened' | 'unknown' {
		const cabinetDoors = $robotStatus?.robot_status?.cabinet_doors;
		if (!cabinetDoors || typeof cabinetDoors !== 'object') {
			return 'unknown';
		}

		const state = cabinetDoors as Record<string, unknown>;
		if (typeof state.top_closed !== 'boolean' || typeof state.bottom_closed !== 'boolean') {
			return 'unknown';
		}

		return state.top_closed === true && state.bottom_closed === true ? 'closed' : 'opened';
	}

	function getBypassSafetyGuard(): boolean {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return false;
		}

		return (safety as Record<string, unknown>).bypassed === true;
	}

	function getComponentBypass(component: SafetyComponent): boolean {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return false;
		}
		const componentBypasses = (safety as Record<string, unknown>).component_bypasses;
		if (!componentBypasses || typeof componentBypasses !== 'object') {
			return false;
		}
		return (componentBypasses as Record<string, unknown>)[component] === true;
	}

	function getSafetyAwaitingAck(): boolean {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return false;
		}
		return (safety as Record<string, unknown>).awaiting_ack === true;
	}

	// The server decides whether an acknowledgement would clear every active source.
	function getSafetyCanAcknowledge(): boolean {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return false;
		}
		return (safety as Record<string, unknown>).can_acknowledge === true;
	}

	function getSafetyActiveSources(): string[] {
		const safety = $robotStatus?.robot_status?.safety;
		if (!safety || typeof safety !== 'object') {
			return [];
		}
		const activeSources = (safety as Record<string, unknown>).active_sources;
		if (!Array.isArray(activeSources)) {
			return [];
		}
		return activeSources.filter((source): source is string => typeof source === 'string');
	}

	async function didClickAcknowledgeSafety(): Promise<void> {
		isAcknowledgingSafety = true;

		try {
			await acknowledgeSafety();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The acknowledgement failed.'));
		} finally {
			isAcknowledgingSafety = false;
		}
	}

	async function didClickCabinetUnlock(): Promise<void> {
		isUnlockingCabinet = true;

		try {
			await controlCabinetRelease('release');
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The cabinet did not unlock.'));
		} finally {
			isUnlockingCabinet = false;
		}
	}

	async function didClickBypassSafetyGuard(): Promise<void> {
		const shouldBypassSafetyGuard = !getBypassSafetyGuard();
		isUpdatingSafetyOverride = true;
		safetyOverrideError = '';

		try {
			await setBypassSafetyGuard(shouldBypassSafetyGuard);
		} catch (err) {
			safetyOverrideError =
				err instanceof Error ? err.message : t('Failed to update safety override.');
		} finally {
			isUpdatingSafetyOverride = false;
		}
	}

	async function didClickBypassComponent(component: SafetyComponent): Promise<void> {
		const shouldBypass = !getComponentBypass(component);
		componentUpdating = { ...componentUpdating, [component]: true };
		componentErrors = { ...componentErrors, [component]: '' };

		try {
			await setBypassSafetyComponent(component, shouldBypass);
		} catch (err) {
			const message = err instanceof Error ? err.message : t('Failed to update safety override.');
			componentErrors = { ...componentErrors, [component]: message };
		} finally {
			componentUpdating = { ...componentUpdating, [component]: false };
		}
	}

	async function didClickHome(): Promise<void> {
		isHomingRobot = true;

		try {
			await apiFetch('/robot/commands', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ command: 'home' })
			});
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t('The home command failed.'));
		} finally {
			isHomingRobot = false;
		}
	}

	async function loadHomeOnInit(): Promise<void> {
		isLoadingHomeOnInit = true;
		homeOnInitError = '';

		try {
			const data = await apiFetch<{ home_on_init: boolean }>('/system/home-on-init');
			homeOnInit = data.home_on_init;
		} catch (err) {
			homeOnInitError = err instanceof Error ? err.message : t('Failed to load homing setting.');
		} finally {
			isLoadingHomeOnInit = false;
		}
	}

	async function didClickHomeOnInit(): Promise<void> {
		const shouldHomeOnInit = !homeOnInit;
		isUpdatingHomeOnInit = true;
		homeOnInitError = '';

		try {
			const data = await apiFetch<{ home_on_init: boolean }>('/system/home-on-init', {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ home_on_init: shouldHomeOnInit })
			});
			homeOnInit = data.home_on_init;
		} catch (err) {
			homeOnInitError = err instanceof Error ? err.message : t('Failed to update homing setting.');
		} finally {
			isUpdatingHomeOnInit = false;
		}
	}

	async function loadSentryReporting(): Promise<void> {
		sentryReportingError = '';

		try {
			sentryReporting = await apiFetch<SentryReporting>('/system/sentry-reporting');
		} catch (err) {
			sentryReportingError =
				err instanceof Error ? err.message : t('Failed to load Sentry setting.');
		}
	}

	async function didClickSentryReporting(): Promise<void> {
		if (sentryReporting === null) return;
		isUpdatingSentryReporting = true;
		sentryReportingError = '';

		try {
			sentryReporting = await apiFetch<SentryReporting>('/system/sentry-reporting', {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ enabled: !sentryReporting.enabled })
			});
		} catch (err) {
			sentryReportingError =
				err instanceof Error ? err.message : t('Failed to update Sentry setting.');
		} finally {
			isUpdatingSentryReporting = false;
		}
	}

	async function didClickRestartApi(): Promise<void> {
		isRestartingApi = true;
		restartApiError = '';

		try {
			await apiFetch('/system/restart', {
				method: 'POST'
			});
			setTimeout(() => {
				isRestartingApi = false;
			}, RESTART_BUTTON_RESET_MS);
		} catch (err) {
			restartApiError = err instanceof Error ? err.message : t('Failed to restart API.');
			isRestartingApi = false;
		}
	}

	const HIDDEN_COMMAND_FIELDS = new Set(['command_id']);

	function formatCommand(
		command: Record<string, unknown> | null | undefined
	): Array<{ field: string; value: string }> {
		if (!command || typeof command !== 'object') {
			return [];
		}
		const entries: Array<{ field: string; value: string }> = [];
		for (const [key, value] of Object.entries(command)) {
			if (value === null || value === undefined || HIDDEN_COMMAND_FIELDS.has(key)) {
				continue;
			}
			if (key === 'location') {
				entries.push({ field: key, value: formatLocation(value) });
				continue;
			}
			if (typeof value === 'object' && !Array.isArray(value)) {
				for (const [innerKey, innerValue] of Object.entries(value)) {
					entries.push({ field: `${key}.${innerKey}`, value: formatValue(innerValue) });
				}
			} else {
				entries.push({ field: key, value: formatValue(value) });
			}
		}
		return entries;
	}

	// Storage coordinates read as a single module:shelf:cell label (F:0:0), with
	// the module initial taken from the vocabulary the location itself speaks.
	function formatLocation(location: unknown): string {
		if (!location || typeof location !== 'object') {
			return formatValue(location);
		}
		const record = location as Record<string, unknown>;
		const index = sideIndex(record.side);
		if (index === null) {
			return formatValue(location);
		}
		const vocabulary = vocabularyOfToken(record.side) ?? activeVocabulary();
		const parts = [sideInitial(index, vocabulary)];
		for (const key of ['shelf_idx', 'cell_idx']) {
			const value = record[key];
			parts.push(typeof value === 'number' ? String(value) : '?');
		}
		return parts.join(':');
	}

	function formatValue(value: unknown): string {
		if (typeof value === 'string') {
			return value;
		}
		if (typeof value === 'number' || typeof value === 'boolean') {
			return String(value);
		}
		return JSON.stringify(value);
	}

	async function loadSystemInfo(): Promise<void> {
		try {
			const data = await apiFetch<{
				device_id: string;
				device_alias: string | null;
				lan_ip: string | null;
			}>('/system/info');

			deviceId = data.device_id;
			deviceAlias = data.device_alias ?? '';
			lanIp = data.lan_ip ?? '';
		} catch {
			deviceId = '';
			deviceAlias = '';
			lanIp = '';
		}
	}

	async function loadOperatingMode(): Promise<void> {
		try {
			const data = await apiFetch<{ mode: string }>('/system/mode');
			operatingMode = data.mode;
		} catch {
			operatingMode = '';
		}
	}

	onMount(() => {
		loadSystemInfo();
		loadHomeOnInit();
		loadSentryReporting();
		loadOperatingMode();
	});
</script>

<svelte:head>
	<title>{t('Status • Openshelf')}</title>
</svelte:head>

{#if $robotInit !== null && $robotInit.phase !== 'ready' && $robotInit.phase !== 'disabled'}
	<InitProgress init={$robotInit} />
{/if}

<div class="status-grid">
	<div class="status-column">
		<div class="scroll-x">
			<table>
				<thead>
					<tr>
						<th colspan="2">{t('system information')}</th>
					</tr>
				</thead>
				<tbody>
					<tr>
						<td class="label-cell">{t('device id')}</td>
						<td class="value-cell">{deviceId || t('loading...')}</td>
					</tr>
					<tr>
						<td class="label-cell">{t('device alias')}</td>
						<td class="value-cell">{deviceAlias || '—'}</td>
					</tr>
					<tr>
						<td class="label-cell">{t('operating mode')}</td>
						<td class="value-cell">{operatingMode || '—'}</td>
					</tr>
					<tr>
						<td class="label-cell">{t('lan ip')}</td>
						<td class="value-cell">{lanIp || t('loading...')}</td>
					</tr>
				</tbody>
			</table>
		</div>

		<div class="scroll-x">
			<table>
				<thead>
					<tr>
						<th colspan="2">{t('control loop override')}</th>
					</tr>
				</thead>
				<tbody>
					<tr>
						<td class="label-cell">{t('homing on startup')}</td>
						<td class="value-cell">
							<div class="status-action-cell">
								<span
									>{isLoadingHomeOnInit === true
										? t('loading...')
										: homeOnInit
											? t('enabled')
											: t('disabled')}</span
								>
								<button
									disabled={isLoadingHomeOnInit === true || isUpdatingHomeOnInit === true}
									onclick={didClickHomeOnInit}
								>
									{homeOnInit ? t('DISABLE') : t('ENABLE')}
								</button>
							</div>
							{#if homeOnInitError !== ''}
								<ErrorMessage message={homeOnInitError} />
							{/if}
						</td>
					</tr>
					<tr>
						<td class="label-cell">{t('sentry error reporting')}</td>
						<td class="value-cell">
							<div class="status-action-cell">
								<span
									>{sentryReporting === null
										? t('loading...')
										: t(
												sentryReporting.initialized
													? '{state}'
													: '{state} (sdk not initialized)',
												{ state: t(sentryReporting.enabled ? 'enabled' : 'disabled') }
											)}</span
								>
								<button
									disabled={sentryReporting === null || isUpdatingSentryReporting === true}
									onclick={didClickSentryReporting}
								>
									{sentryReporting?.enabled ? t('DISABLE') : t('ENABLE')}
								</button>
							</div>
							{#if sentryReportingError !== ''}
								<ErrorMessage message={sentryReportingError} />
							{/if}
						</td>
					</tr>
					{#if $robotStatus}
						<tr>
							<td class="label-cell">{t('bypass safety guard')}</td>
							<td class="value-cell">
								<div class="status-action-cell">
									<span class:enabled-danger={getBypassSafetyGuard() === true}>
										{getBypassSafetyGuard() ? t('enabled') : t('disabled')}
									</span>
									<button
										disabled={isUpdatingSafetyOverride === true}
										onclick={didClickBypassSafetyGuard}
									>
										{getBypassSafetyGuard() ? t('DISABLE') : t('ENABLE')}
									</button>
								</div>
								{#if safetyOverrideError !== ''}
									<ErrorMessage message={safetyOverrideError} />
								{/if}
							</td>
						</tr>
						{#each safetyComponents as component (component.key)}
							<tr>
								<td class="label-cell">{t(component.label)}</td>
								<td class="value-cell">
									<div class="status-action-cell">
										<span class:enabled-danger={getComponentBypass(component.key) === true}>
											{getComponentBypass(component.key) ? t('enabled') : t('disabled')}
										</span>
										<button
											disabled={componentUpdating[component.key] === true}
											onclick={() => didClickBypassComponent(component.key)}
										>
											{getComponentBypass(component.key) ? t('DISABLE') : t('ENABLE')}
										</button>
									</div>
									{#if componentErrors[component.key] !== ''}
										<ErrorMessage message={componentErrors[component.key]} />
									{/if}
								</td>
							</tr>
						{/each}
					{/if}
				</tbody>
			</table>
		</div>
	</div>

	<div class="status-column">
		{#if $robotStatus}
			<div class="scroll-x">
				<table>
					<thead>
						<tr>
							<th colspan="2">{t('robot state')}</th>
						</tr>
					</thead>
					<tbody>
						<tr>
							<td class="label-cell">{t('worker running')}</td>
							<td class="value-cell">
								<div class="status-action-cell">
									<span>{$robotStatus.running ? t('yes') : t('no')}</span>
									<button
										disabled={isRestartingApi === true}
										onclick={didClickRestartApi}>{t('RESTART')}</button
									>
								</div>
								{#if restartApiError !== ''}
									<ErrorMessage message={restartApiError} />
								{/if}
							</td>
						</tr>
						<tr>
							<td class="label-cell">{t('io box')}</td>
							<td class="value-cell">
								{getIoBoxOccupied() ? t('occupied') : t('empty')}
							</td>
						</tr>
						<tr>
							<td class="label-cell">{t('light curtain')}</td>
							<td class="value-cell">
								{#if getLightCurtainBlocked() === null}
									{t('disabled')}
								{:else if getLightCurtainBlocked() === true}
									{t('blocked')}
								{:else if getLightCurtainBlocked() === false}
									{t('clear')}
								{:else}
									{t('unknown')}
								{/if}
							</td>
						</tr>
						<tr>
							<td class="label-cell">{t('cabinet')}</td>
							<td class="value-cell">
								<div class="status-action-cell">
									<span>{t(getCabinetStatus())}</span>
									<button
										disabled={isUnlockingCabinet === true || getCabinetStatus() !== 'closed'}
										onclick={didClickCabinetUnlock}>{t('UNLOCK')}</button
									>
								</div>
							</td>
						</tr>
						<tr>
							<td class="label-cell">{t('home required')}</td>
							<td class="value-cell">
								<div class="status-action-cell">
									<span>
										{#if $robotStatus.needs_home}
											{t('yes')}
										{:else}
											{t('no')}
										{/if}
									</span>
									<button
										disabled={$robotStatus.needs_home !== true || isHomingRobot === true}
										onclick={didClickHome}>{t('HOME')}</button
									>
								</div>
							</td>
						</tr>
						<tr>
							<td class="label-cell">{t('ack required')}</td>
							<td class="value-cell">
								<div class="status-action-cell">
									<span>
										{#if getSafetyAwaitingAck()}
											{getSafetyCanAcknowledge() !== true
												? t('yes ({sources})', {
														sources: getSafetyActiveSources()
															.map((source) => source.replace(/_/g, ' '))
															.join(', ')
													})
												: t('yes')}
										{:else}
											{t('no')}
										{/if}
									</span>
									<button
										disabled={getSafetyCanAcknowledge() !== true || isAcknowledgingSafety === true}
										onclick={didClickAcknowledgeSafety}>{t('ACK')}</button
									>
								</div>
							</td>
						</tr>
					</tbody>
				</table>
			</div>

			{#if $robotStatus.current_command}
				<div class="scroll-x">
					<table>
						<thead>
							<tr>
								<th colspan="2">{t('current command')}</th>
							</tr>
						</thead>
						<tbody>
							{#each formatCommand($robotStatus.current_command) as entry}
								<tr>
									<td class="label-cell">{entry.field}</td>
									<td class="value-cell">{entry.value}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{/if}
		{/if}
	</div>
</div>

<style>
	.status-grid {
		display: grid;
		grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
		gap: 1.5em;
		align-items: start;
	}

	.status-column {
		display: flex;
		flex-direction: column;
		gap: 1.5em;
	}

	table {
		width: 100%;
	}

	.value-cell {
		width: 100%;
	}

	.label-cell {
		white-space: nowrap;
	}

	@media (max-width: 900px) {
		.status-grid {
			grid-template-columns: minmax(0, 1fr);
		}
	}

	.status-action-cell {
		display: flex;
		justify-content: space-between;
		align-items: center;
		gap: 1em;
	}

	.enabled-danger {
		color: #dc2626;
	}
</style>

<script lang="ts">
	import { page } from '$app/stores';
	import { browser } from '$app/environment';
	import { onMount } from 'svelte';
	import {
		apiFetch,
		buildAuthenticatedUrl,
		consumeHandoff,
		createReconnectingEventSource,
		developerPin,
		getFridge,
		getSizerStatus,
		isAuthenticated,
		loginAsDeveloper,
		robotInit,
		robotStatus,
		robotStatusError,
		type RobotInitState,
		type WorkerStatusPayload
	} from '$lib';
	import { devicePath, stripDeviceId } from '$lib/nav';
	import { t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';
	import GripperActivationToast from '$lib/components/GripperActivationToast.svelte';
	import NeedsHomeToast from '$lib/components/NeedsHomeToast.svelte';
	import RemoteStopButton from '$lib/components/RemoteStopButton.svelte';
	import SafetyAckAlert from '$lib/components/SafetyAckAlert.svelte';
	import ToastStack from '$lib/components/ToastStack.svelte';
	import '../app.css';

	const version = import.meta.env.PUBLIC_VERSION;

	type NavLink = {
		href: string;
		label: string;
		requiresSizer?: boolean;
		requiresFridge?: boolean;
	};

	const links: NavLink[] = [
		{ href: '/', label: 'status' },
		{ href: '/config', label: 'config' },
		{ href: '/storage', label: 'storage' },
		{ href: '/camera', label: 'cameras' },
		{ href: '/motors', label: 'motors' }
	];

	// pages used less often share the "more" item, which opens them as a second row, so
	// the first row fits the robot's 1024px wide screen
	const moreLinks: NavLink[] = [
		{ href: '/scale', label: 'scale' },
		{ href: '/sizer', label: 'sizer', requiresSizer: true },
		{ href: '/fridge', label: 'fridge', requiresFridge: true },
		{ href: '/scanner', label: 'scanner' },
		{ href: '/printer', label: 'printer' },
		{ href: '/wifi', label: 'wifi' }
	];

	// Consume any kiosk handoff cookie synchronously before child pages mount and fire API calls.
	if (browser === true) {
		consumeHandoff();
	}

	// the close button returns to the robot's own kiosk, which only exists on the robot
	const isOnRobot = ['localhost', '127.0.0.1', '[::1]'].includes(document.location.hostname);

	let { children } = $props();
	let authReady = $state(false);
	let apiState = $state<'unknown' | 'down' | 'up'>('unknown');
	let deviceLabel = $state('');
	let isSizerEnabled = $state(false);
	let isFridgeEnabled = $state(false);
	let statusStream: ReturnType<typeof createReconnectingEventSource> | null = null;

	const isMoreOpen = $derived(
		moreLinks.some((link) => isActiveLink(link.href, $page.url.pathname))
	);

	// Status stream faults have no page of their own, so the layout reports them to the
	// toast queue: the message changes when the fault changes and goes empty once the
	// stream recovers, which is what ends the condition.
	const streamState = createToastSource('error');

	$effect(() => {
		streamState.report($robotStatusError);
	});

	async function loadNavigationState(): Promise<void> {
		const [systemInfo, sizerStatus] = await Promise.allSettled([
			apiFetch<{ device_id: string; device_alias: string | null }>('/system/info'),
			getSizerStatus()
		]);

		if (systemInfo.status === 'fulfilled') {
			const alias = systemInfo.value.device_alias?.trim();
			deviceLabel = (alias || systemInfo.value.device_id).toUpperCase();
		}

		isSizerEnabled = sizerStatus.status === 'fulfilled' && sizerStatus.value.enabled === true;
	}

	// On its own: an unplugged fridge takes seconds to time out and must not hold up the rest.
	async function loadFridgeLink(): Promise<void> {
		try {
			isFridgeEnabled = (await getFridge()).enabled;
		} catch {
			isFridgeEnabled = false;
		}
	}

	function setApiState(state: 'unknown' | 'down' | 'up'): void {
		apiState = state;
	}

	async function probeApiState(): Promise<void> {
		try {
			const response = await fetch(buildAuthenticatedUrl('/robot/status'), {
				headers: { Accept: 'text/event-stream' }
			});
			await response.body?.cancel();
			setApiState(response.status >= 500 ? 'down' : 'up');
		} catch {
			setApiState('down');
		}
	}

	function isActiveLink(href: string, currentPath: string): boolean {
		const path = stripDeviceId(currentPath);

		if (href === '/') {
			return path === '/';
		}
		return path.startsWith(href);
	}

	function didReceiveRobotStatus(raw: string): void {
		try {
			robotStatus.set(JSON.parse(raw) as WorkerStatusPayload);
			robotStatusError.set('');
			setApiState('up');
		} catch {
			robotStatusError.set('Failed to parse the robot status payload.');
		}
	}

	onMount(() => {
		if (browser === false) {
			return;
		}

		async function startStatusStream(): Promise<void> {
			consumeHandoff();
			void probeApiState();

			if (isAuthenticated() === false && developerPin() !== null) {
				try {
					await loginAsDeveloper();
				} catch (error) {
					postToast('error', error instanceof Error ? error.message : t('The developer sign-in failed.'));
				}
			}

			authReady = true;
			void loadNavigationState();
			void loadFridgeLink();

			const stream = createReconnectingEventSource({
				path: '/robot/status',
				refreshAuthenticationOnError: true,
				onOpen: () => {
					setApiState('up');
					robotStatusError.set('');
				},
				onMessage: (event) => {
					didReceiveRobotStatus(event.data);
				},
				onError: () => {
					setApiState('down');
					robotStatusError.set('Lost connection to the robot status stream.');
				},
				events: {
					init_progress: (event) => {
						if (event instanceof MessageEvent === false) {
							return;
						}

						try {
							const init = JSON.parse(event.data) as RobotInitState;
							robotInit.set(init);
							// Degraded only follows a running robot (a motor failed to home, say), so its
							// status stays valid; clearing it would also drop the needs-home prompt.
							if (init.phase === 'initializing' || init.phase === 'failed') {
								robotStatus.set(null);
							}
							setApiState('up');
						} catch {
							// ignore malformed init progress payloads
						}
					}
				}
			});
			statusStream = stream;
			stream.connect();
		}

		void startStatusStream();

		return () => {
			statusStream?.close();
			statusStream = null;
		};
	});
</script>

<svelte:head>
	<link rel="icon" href="/favicon.png" type="image/png" sizes="32x32" />
	<title>{t('Dev UI • Openshelf')}</title>
</svelte:head>

<nav>
	<ul>
		{#each links as link}
			<li>
				<a
					href={devicePath(link.href)}
					class:active={isActiveLink(link.href, $page.url.pathname)}
				>
					{t(link.label)}
				</a>
			</li>
		{/each}

		<li>
			<a href={devicePath(moreLinks[0].href)} class:active={isMoreOpen}>{t('more')}</a>
		</li>

		<li class="spacer-flexible"></li>

		{#if deviceLabel !== ''}
			<li class="device-label">{deviceLabel}</li>
		{/if}

		{#if isOnRobot === true}
			<li>
				<a href={`http://${document.location.hostname}:8888/`} class="close-btn">{t('Close')}</a>
			</li>
		{/if}

	</ul>

	{#if isMoreOpen === true}
		<ul>
			{#each moreLinks as link}
				{#if (link.requiresSizer !== true || isSizerEnabled === true) && (link.requiresFridge !== true || isFridgeEnabled === true)}
					<li>
						<a
							href={devicePath(link.href)}
							class:active={isActiveLink(link.href, $page.url.pathname)}
						>
							{t(link.label)}
						</a>
					</li>
				{/if}
			{/each}
		</ul>
	{/if}
</nav>

<main>
	{@render children?.()}
</main>

<GripperActivationToast />
<NeedsHomeToast />
<SafetyAckAlert />

{#if apiState === 'down'}
	<div class="connection-overlay">
		<div class="connection-message">{t('DEVICE OR API IS UNREACHABLE')}</div>
	</div>
{:else if authReady === false}
	<div class="connection-overlay">
		<div class="connection-message">{t('AUTHENTICATING, PLEASE WAIT')}</div>
	</div>
{:else if apiState === 'unknown'}
	<div class="connection-overlay">
		<div class="connection-message">{t('CONNECTING, PLEASE WAIT')}</div>
	</div>
{/if}

<RemoteStopButton isReady={authReady} />
<ToastStack />

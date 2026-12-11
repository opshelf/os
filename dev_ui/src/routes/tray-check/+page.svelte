<script lang="ts">
	import { apiFetch, buildAuthenticatedUrl } from '$lib/api';
	import { t } from '$lib/i18n.svelte';
	import { postToast } from '$lib/toasts';

	type CheckResult = { verdict: string; details: Record<string, unknown> };
	type Calibration = { frames: number; coverage: number[]; verdicts: string[] };

	let busy = $state(false);
	let result: CheckResult | null = $state(null);
	let calibration: Calibration | null = $state(null);
	let frameVersion = $state(0);

	const frameUrl = $derived.by(() => {
		if (frameVersion === 0) {
			return null;
		}
		const url = buildAuthenticatedUrl('/calibration/tray-clear/frame');
		return `${url}${url.includes('?') ? '&' : '?'}v=${frameVersion}`;
	});

	async function run(action: () => Promise<void>, fallback: string): Promise<void> {
		busy = true;
		try {
			await action();
			frameVersion += 1;
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : t(fallback));
		} finally {
			busy = false;
		}
	}

	function checkNow(): Promise<void> {
		return run(async () => {
			result = await apiFetch<CheckResult>('/calibration/tray-clear/check', { method: 'POST' });
		}, 'The tray check did not run.');
	}

	let learning: number | null = $state(null);

	function relearn(): Promise<void> {
		return run(async () => {
			const response = await apiFetch<{ learn_frames: number }>('/calibration/tray-clear/calibration', { method: 'DELETE' });
			learning = response.learn_frames;
			calibration = null;
		}, 'The tray check calibration was not cleared.');
	}

	function calibrate(): Promise<void> {
		return run(async () => {
			calibration = await apiFetch<Calibration>('/calibration/tray-clear/calibrate', { method: 'POST' });
			result = null;
		}, 'The tray check calibration did not run.');
	}
</script>

<svelte:head>
	<title>{t('Tray check • Openshelf')}</title>
</svelte:head>

<p>{t('Checks the tool camera for a tray left on the tool. Nothing moves.')}</p>

<div class="actions">
	<button disabled={busy} onclick={checkNow}>{t('check now')}</button>
	<button disabled={busy} onclick={calibrate}>{t('calibrate on the empty tool')}</button>
	<button disabled={busy} onclick={relearn}>{t('learn from the next places')}</button>
</div>

{#if learning !== null}
	<p>{t('The check learns the edge from the next {count} shelf places and stops nothing until then.', { count: learning })}</p>
{/if}

{#if calibration !== null}
	<p>{t('calibrated from {count} frames, coverage {coverage}', { count: calibration.frames, coverage: calibration.coverage.join(' ') })}</p>
{/if}

{#if result !== null}
	<p class="verdict {result.verdict}">{t(result.verdict)}</p>
	<pre>{JSON.stringify(result.details, null, 2)}</pre>
{/if}

{#if frameUrl !== null}
	<img src={frameUrl} alt={t('last tray check frame')} />
{/if}

<style>
	.actions {
		display: flex;
		gap: 1em;
		margin-bottom: 1em;
	}

	.verdict {
		display: inline-block;
		padding: 0.2em 0.6em;
		border: 2px solid black;
	}

	.verdict.clear {
		border-color: green;
	}

	.verdict.blocked {
		border-color: red;
	}

	.verdict.unknown {
		border-color: orange;
	}

	img {
		display: block;
		max-width: 100%;
		image-rendering: pixelated;
	}

	pre {
		max-height: 20em;
		overflow: auto;
	}
</style>

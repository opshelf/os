<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import {
		buildAuthenticatedUrl,
		captureIOCameraCalibration,
		captureIOCameraDetection,
		confirmIOCameraCalibration,
		ensureValidToken,
		isAuthenticated,
		type IOCameraCapture,
		type IOCameraDetection,
		type IOCameraDetectionCapture,
		type IOCameraEdgeDistances,
		type PixelCoordinate
	} from '$lib';
	import { errorText, t } from '$lib/i18n.svelte';
	import { createToastSource, postToast } from '$lib/toasts';

	// The sizer owns the IO box camera, so its stream is the IO camera feed.
	const STREAM_PATH = '/camera/iobox_sizer';
	const STREAM_RETRY_MS = 5000;
	const STREAM_FAULT = 'Unable to display the camera stream. Verify the camera is running.';

	let streamUrl = $state('');
	// At most one of these is set: the result of the last capture.
	let capture = $state<IOCameraCapture | null>(null);
	let detectionCapture = $state<IOCameraDetectionCapture | null>(null);
	let isCapturing = $state(false);
	let isConfirming = $state(false);
	let isConfirmed = $state(false);

	let retryTimer: ReturnType<typeof setTimeout> | null = null;
	let isDestroyed = false;
	const streamFault = createToastSource('error');

	const SHAPE_LABELS: Record<IOCameraDetection['kind'], string> = {
		circle: 'circle',
		rectangle: 'rectangle',
		square: 'square with round cap'
	};
	const EDGES: { side: keyof IOCameraEdgeDistances; label: string }[] = [
		{ side: 'left', label: 'centroid to left edge' },
		{ side: 'right', label: 'centroid to right edge' },
		{ side: 'back', label: 'centroid to back edge' },
		{ side: 'front', label: 'centroid to front edge' }
	];

	const processedImage = $derived(capture?.image_base64 ?? detectionCapture?.image_base64 ?? null);
	const detection = $derived(detectionCapture?.detection ?? null);
	const isBusy = $derived(isCapturing || isConfirming);
	const canConfirm = $derived(
		capture !== null && capture.capture_id !== null && isConfirmed === false && isBusy === false
	);

	async function startStream(): Promise<void> {
		if (isAuthenticated() === true) {
			try {
				await ensureValidToken();
			} catch {
				// The stream request fails without a valid token and is retried.
			}
		}

		if (isDestroyed === true || document.hidden === true) {
			return;
		}

		// the timestamp makes a retry a new request instead of the failed one
		const url = new URL(buildAuthenticatedUrl(STREAM_PATH), window.location.href);
		url.searchParams.set('t', String(Date.now()));
		streamUrl = url.toString();
	}

	function stopStream(): void {
		if (retryTimer !== null) {
			clearTimeout(retryTimer);
			retryTimer = null;
		}

		streamUrl = '';
	}

	function didStreamLoad(): void {
		streamFault.report('');
	}

	function didStreamError(): void {
		stopStream();
		streamFault.report(t(STREAM_FAULT), { key: STREAM_FAULT });
		retryTimer = setTimeout(startStream, STREAM_RETRY_MS);
	}

	// Browsers cut or freeze the stream of a hidden tab, so stop it and start fresh on return.
	function didChangeVisibility(): void {
		stopStream();

		if (document.hidden === false) {
			void startStream();
		}
	}

	function postError(err: unknown, fallback: string): void {
		postToast('error', err instanceof Error ? err.message : t(fallback));
	}

	async function didClickCaptureCalibration(): Promise<void> {
		isCapturing = true;
		// The server drops the previous capture as soon as a new one starts.
		capture = null;
		detectionCapture = null;
		isConfirmed = false;

		try {
			capture = await captureIOCameraCalibration();

			if (capture.error !== null) {
				postToast('error', errorText(capture.error_code ?? '', capture.error));
			}
		} catch (err) {
			postError(err, 'Failed to capture the image.');
		} finally {
			isCapturing = false;
		}
	}

	async function didClickCaptureDetection(): Promise<void> {
		isCapturing = true;
		// An unconfirmed calibration goes too: its image is no longer there to check.
		capture = null;
		detectionCapture = null;
		isConfirmed = false;

		try {
			detectionCapture = await captureIOCameraDetection();

			if (detectionCapture.error !== null) {
				postToast('error', errorText(detectionCapture.error_code ?? '', detectionCapture.error));
			}
		} catch (err) {
			postError(err, 'Failed to capture the image.');
		} finally {
			isCapturing = false;
		}
	}

	async function didClickConfirm(): Promise<void> {
		if (capture === null || capture.capture_id === null) {
			return;
		}

		isConfirming = true;

		try {
			await confirmIOCameraCalibration(capture.capture_id);
			isConfirmed = true;
			postToast('status', t('Camera calibration saved.'));
		} catch (err) {
			postError(err, 'Failed to save the camera calibration.');
		} finally {
			isConfirming = false;
		}
	}

	function formatPair(value: PixelCoordinate, separator: string): string {
		return `${value.x.toFixed(1)}${separator}${value.y.toFixed(1)}`;
	}

	onMount(() => {
		void startStream();
	});

	onDestroy(() => {
		isDestroyed = true;
		stopStream();
		streamFault.release();
	});
</script>

<svelte:document onvisibilitychange={didChangeVisibility} />

<svelte:head>
	<title>{t('IO camera • Openshelf')}</title>
</svelte:head>

<p>
	{t(
		'To calibrate, empty the IO box and capture a calibration image. Confirm only if the red rectangle follows the baseplate edges and the green circles sit on the four screws.'
	)}
</p>
<p>
	{t(
		'To test detection, place an item in the IO box and capture a detection image. The camera must be calibrated first.'
	)}
</p>

<div class="panes">
	<section>
		<h2>{t('live feed')}</h2>
		<div class="frame">
			{#if streamUrl !== ''}
				<img src={streamUrl} alt={t('camera feed')} onload={didStreamLoad} onerror={didStreamError} />
			{/if}
		</div>
		<div class="actions">
			<button type="button" onclick={didClickCaptureCalibration} disabled={isBusy}
				>{t('Capture Image - Calibration')}</button
			>
			<button type="button" onclick={didClickCaptureDetection} disabled={isBusy}
				>{t('Capture Image - Detection')}</button
			>
		</div>
	</section>

	<section>
		<h2>{t('processed image')}</h2>
		<div class="frame">
			{#if processedImage !== null}
				<img src={`data:image/jpeg;base64,${processedImage}`} alt={t('processed image')} />
			{:else}
				<span>{t('no image captured')}</span>
			{/if}
		</div>
		<button type="button" onclick={didClickConfirm} disabled={canConfirm === false}
			>{t('confirm calibration')}</button
		>

		{#if capture !== null && capture.measured !== null}
			<table>
				<thead>
					<tr><th colspan="2">{t('measured values (px)')}</th></tr>
				</thead>
				<tbody>
					<tr><td>{t('screw pitch')}</td><td>{formatPair(capture.measured.screw_pitch_px, ' × ')}</td></tr>
					<tr
						><td>{t('screw radius')}</td><td>{capture.measured.screw_radius_px?.toFixed(1) ?? t('none')}</td
						></tr
					>
					<tr><td>{t('baseplate origin')}</td><td>{formatPair(capture.measured.base_origin_px, ', ')}</td></tr>
					<tr><td>{t('baseplate size')}</td><td>{formatPair(capture.measured.base_size_px, ' × ')}</td></tr>
					<tr><td>{t('centerline')}</td><td>{capture.measured.centerline_px.toFixed(1)}</td></tr>
				</tbody>
			</table>
		{/if}

		{#if detection !== null}
			<table>
				<thead>
					<tr><th colspan="2">{t('detected item')}</th></tr>
				</thead>
				<tbody>
					<tr><td>{t('shape')}</td><td>{t(SHAPE_LABELS[detection.kind])}</td></tr>
					<tr
						><td>{detection.kind === 'circle' ? t('width (radius)') : t('width')}</td><td
							>{detection.width_mm.toFixed(1)} mm</td
						></tr
					>
					<tr
						><td>{detection.kind === 'circle' ? t('length (radius)') : t('length')}</td><td
							>{detection.length_mm.toFixed(1)} mm</td
						></tr
					>
					<tr><td>{t('centroid (px)')}</td><td>{formatPair(detection.centroid_px, ', ')}</td></tr>
					{#each EDGES as { side, label } (side)}
						<tr
							><td>{t(label)}</td><td
								>{detection.edge_distances_mm[side].toFixed(1)} mm ({detection.edge_distances_px[side].toFixed(
									1
								)} px)</td
							></tr
						>
					{/each}
				</tbody>
			</table>
		{/if}
	</section>
</div>

<style>
	.panes {
		display: grid;
		grid-template-columns: repeat(2, minmax(0, 1fr));
		gap: 1.5em;
		align-items: start;
		margin-top: 1.5em;
	}

	@media (max-width: 700px) {
		.panes {
			grid-template-columns: minmax(0, 1fr);
		}
	}

	h2 {
		margin: 0 0 0.5em;
		font-size: 1em;
		font-weight: normal;
	}

	.frame {
		display: flex;
		align-items: center;
		justify-content: center;
		aspect-ratio: 16 / 9;
		margin-bottom: 1em;
		border: 1px solid black;
	}

	.frame img {
		display: block;
		margin: 0;
		width: 100%;
		height: 100%;
		object-fit: contain;
	}

	.actions {
		display: flex;
		flex-wrap: wrap;
		gap: 0.5em;
	}

	table {
		margin-top: 1.5em;
	}
</style>

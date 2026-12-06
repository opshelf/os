<script lang="ts">
	import { browser } from '$app/environment';
	import { onDestroy, onMount } from 'svelte';
	import {
		apiFetch,
		buildAuthenticatedUrl,
		buildAuthenticatedWsUrl,
		ensureValidToken,
		isAuthenticated
	} from '$lib';
	import { H264StreamPlayer, isWebCodecsAvailable } from '$lib/h264-stream';
	import { t } from '$lib/i18n.svelte';
	import { interpolate } from '$lib/i18n/messages';
	import { createToastSource } from '$lib/toasts';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';

	type CameraInfo = {
		id: string;
		type: string;
		online: boolean;
	};

	type CamerasResponse = {
		cameras: CameraInfo[];
	};

	const STATUS_POLL_INTERVAL_MS = 5000;
	const MAX_H264_DROPS = 3;

	type CameraLine = [number, number, number, number];
	type Point = {
		x: number;
		y: number;
	};

	let cameras: CameraInfo[] = [];
	let selectedCameraId: string = '';
	let deviceId = '';
	let statusError = '';
	let streamError = false;
	let mjpegErrorDuringTry = false;
	let mjpegFailed = false;
	let loading = true;
	let isImageFlipped = false;
	let isDrawingMode = false;
	let canvasEl: HTMLCanvasElement | null = null;
	let feedCanvasEl: HTMLCanvasElement | null = null;
	let h264Player: H264StreamPlayer | null = null;
	let h264Ready = false;
	const h264FailedFor = new Set<string>();
	const h264DropsFor = new Map<string, number>();
	const h264DecodedFor = new Set<string>();
	const webCodecsSupported = browser && isWebCodecsAvailable();
	let resizeObserver: ResizeObserver | null = null;
	let observedCanvas: HTMLCanvasElement | null = null;
	let cameraLines: CameraLine[] = [];
	let lineStart: Point | null = null;
	let previewEnd: Point | null = null;
	let statusTimer: ReturnType<typeof setInterval> | null = null;
	let cameraStatusUnavailable = false;
	let isPageVisible = browser === false || document.visibilityState === 'visible';
	// Camera availability and stream health are polled live, so report them as a condition
	// that clears automatically when the camera recovers instead of a one-off toast.
	const cameraFault = createToastSource('error');

	$: selectedCamera = cameras.find((c) => c.id === selectedCameraId) ?? null;
	$: isCameraOnline = selectedCamera !== null && selectedCamera.online === true;
	$: streamUrl =
		selectedCameraId !== '' && isCameraOnline === true
			? buildAuthenticatedUrl(`/camera/${selectedCameraId}`)
			: '';
	// Which transport is actually feeding the visible picture: the raw
	// H.264 NALU/WebCodecs path, or the MJPEG decode-worker fallback
	// (also the only path for cameras that do not offer H.264, e.g. H.265).
	$: codecLabel =
		selectedCamera === null
			? ''
			: selectedCamera.online === false
				? t('offline')
				: streamError === true
					? t('error')
					: h264Ready === true
						? 'h264'
						: 'mjpeg';
	$: if (browser === true && selectedCameraId !== '' && deviceId !== '') {
		loadCameraPreferences(selectedCameraId, deviceId);
	}
	$: if (browser === true && canvasEl !== null) {
		observeCanvas(canvasEl);
	}
	$: if (browser === true && feedCanvasEl === null && h264Player !== null) {
		stopH264Player();
	}
	$: if (browser === true && feedCanvasEl !== null && selectedCamera !== null) {
		syncH264Player();
	}
	$: if (browser === true) {
		if (loading === false && statusError === '' && selectedCamera !== null && isCameraOnline === false) {
			const params = { name: selectedCamera.id.replace(/_/g, ' ') };
			cameraFault.report(
				t('The {name} camera is offline. Check that it is powered and reachable, then refresh.', params),
				{
					key: interpolate(
						'The {name} camera is offline. Check that it is powered and reachable, then refresh.',
						params
					)
				}
			);
		} else if (loading === false && statusError === '' && streamError === true) {
			cameraFault.report(
				t('Unable to display the camera stream. Verify the camera is running.'),
				{ key: 'Unable to display the camera stream. Verify the camera is running.' }
			);
		} else {
			cameraFault.report('');
		}
	}
	onMount(() => {
		if (browser === false) {
			return;
		}

		loadPageData();
		statusTimer = setInterval(refreshCameraStatus, STATUS_POLL_INTERVAL_MS);
	});

	onDestroy(() => {
		cameraFault.release();
		stopH264Player();
		resizeObserver?.disconnect();

		if (statusTimer !== null) {
			clearInterval(statusTimer);
		}
	});

	async function loadPageData(): Promise<void> {
		await loadSystemInfo();
		await loadCameras();
	}

	async function loadSystemInfo(): Promise<void> {
		try {
			const response = await apiFetch<{ device_id: string }>('/system/info');
			deviceId = response.device_id;
		} catch {
			deviceId = '';
		}
	}

	async function loadCameras(): Promise<void> {
		loading = true;
		try {
			const response = await apiFetch<CamerasResponse>('/camera');
			cameras = response.cameras;
			statusError = '';
			streamError = false;
			mjpegErrorDuringTry = false;
			mjpegFailed = false;

			selectAvailableCamera();
		} catch (error) {
			statusError = error instanceof Error ? error.message : t('Unable to load cameras.');
		} finally {
			loading = false;
		}
	}

	async function refreshCameraStatus(): Promise<void> {
		if (isPageVisible === false) {
			return;
		}

		await refreshStreamToken();

		if (document.hidden === true) {
			return;
		}

		try {
			const response = await apiFetch<CamerasResponse>('/camera');
			const selectedWasOnline = selectedCamera?.online === true;
			const selectedIsOnline =
				response.cameras.find((camera) => camera.id === selectedCameraId)?.online === true;
			const didComeOnline =
				cameraStatusUnavailable || (selectedWasOnline === false && selectedIsOnline);

			cameras = response.cameras;
			cameraStatusUnavailable = false;

			if (didComeOnline) {
				h264FailedFor.delete(selectedCameraId);
				h264DropsFor.delete(selectedCameraId);
				restartSelectedStream();
			} else if (streamError === true && selectedIsOnline) {
				restartSelectedStream();
			}
		} catch {
			cameraStatusUnavailable = true;
			return;
		}
	}

	// iOS cuts both stream transports of a backgrounded tab and may resume an MJPEG
	// image frozen without an error, so streams stop while hidden and start fresh on return.
	async function didChangeVisibility(): Promise<void> {
		if (document.visibilityState === 'hidden') {
			isPageVisible = false;
			stopH264Player();
			return;
		}

		// The token is not refreshed while hidden, so renew it before any stream
		// URL is built for the restart.
		await refreshStreamToken();

		if (document.hidden === true) {
			return;
		}

		isPageVisible = true;
		restartSelectedStream();
		void refreshCameraStatus();
	}

	async function refreshStreamToken(): Promise<void> {
		if (isAuthenticated() === false) {
			return;
		}

		try {
			await ensureValidToken();
		} catch {
			// The next status poll retries the refresh.
		}
	}

	function restartSelectedStream(): void {
		if (selectedCameraId === '') {
			return;
		}

		// The reactive streamUrl only recomputes when the camera or its status changes,
		// so a restart would reuse the token it was built with.
		if (streamUrl !== '') {
			streamUrl = buildAuthenticatedUrl(`/camera/${selectedCameraId}`);
		}

		streamError = false;
		mjpegErrorDuringTry = false;
		mjpegFailed = false;
		stopH264Player();
	}

	function didSelectCamera(event: Event): void {
		const target = event.target as HTMLSelectElement;
		selectCamera(target.value, true);
	}

	function didToggleImageFlip(): void {
		isImageFlipped = isImageFlipped === false;

		const storageKey = getCameraFlipStorageKey(deviceId, selectedCameraId);

		if (storageKey === null) {
			return;
		}

		localStorage.setItem(storageKey, String(isImageFlipped));
	}

	function didToggleDrawingMode(): void {
		isDrawingMode = isDrawingMode === false;
		lineStart = null;
		previewEnd = null;
		drawLines();
	}

	function didClearLastLine(): void {
		if (cameraLines.length === 0) {
			return;
		}

		cameraLines = cameraLines.slice(0, -1);
		lineStart = null;
		previewEnd = null;
		saveCameraLines();
		drawLines();
	}

	function didStreamError(): void {
		mjpegFailed = true;

		if (h264Ready === false && h264Player !== null) {
			// The WebCodecs primary is still being attempted for this
			// camera; let it run to completion. The key below remounts
			// the img once the attempt fails so a fresh error can still
			// set streamError.
			mjpegErrorDuringTry = true;
			return;
		}

		streamError = true;
	}

	function didStreamLoad(): void {
		streamError = false;
		mjpegFailed = false;
		requestAnimationFrame(() => {
			resizeCanvas();
			drawLines();
		});
	}

	function syncH264Player(): void {
		if (webCodecsSupported === false) {
			return;
		}

		if (selectedCamera === null || isCameraOnline === false) {
			return;
		}

		if (h264Ready === true) {
			return;
		}

		if (h264FailedFor.has(selectedCamera.id)) {
			return;
		}

		if (h264Player !== null && h264Player.isRunning === false) {
			h264Player.stop();
			h264Player = null;
		}

		if (h264Player !== null) {
			return;
		}

		const player = new H264StreamPlayer(feedCanvasEl as HTMLCanvasElement, {
		onFirstFrame: didH264FirstFrame,
		onError: didH264Error
		});
		h264Player = player;
		player.start(
			buildAuthenticatedWsUrl(`/camera/ws/${selectedCamera.id}`)
		);
	}

	function stopH264Player(): void {
		if (h264Player !== null) {
			h264Player.stop();
			h264Player = null;
		}

		h264Ready = false;
	}

	function didH264FirstFrame(): void {
		h264Ready = true;
		if (selectedCamera !== null) {
			h264DecodedFor.add(selectedCamera.id);
		}
		requestAnimationFrame(() => {
			resizeCanvas();
			drawLines();
		});
	}

	function didH264Error(): void {
		if (selectedCamera !== null) {
			// A camera that delivers no WebCodecs stream, or keeps dropping one
			// after decoding frames, stays on the MJPEG fallback for the rest of
			// this session. Other drops are retried on the next status poll.
			const drops = (h264DropsFor.get(selectedCamera.id) ?? 0) + 1;
			h264DropsFor.set(selectedCamera.id, drops);

			if (h264DecodedFor.has(selectedCamera.id) === false || drops >= MAX_H264_DROPS) {
				h264FailedFor.add(selectedCamera.id);
			}
		}

		// The MJPEG image is about to be remounted for a fresh attempt; clear the
		// failed flag so the new image is visible while it loads.
		mjpegFailed = false;
		h264Ready = false;
		h264Player = null;
	}

	function didCanvasClick(event: MouseEvent): void {
		if (isDrawingMode === false || canvasEl === null) {
			return;
		}

		const point = getCanvasPoint(event);

		if (lineStart === null) {
			lineStart = point;
			previewEnd = point;
			drawLines();
			return;
		}

		cameraLines = [...cameraLines, [lineStart.x, lineStart.y, point.x, point.y]];
		lineStart = null;
		previewEnd = null;
		saveCameraLines();
		drawLines();
	}

	function didCanvasMouseMove(event: MouseEvent): void {
		if (isDrawingMode === false || lineStart === null || canvasEl === null) {
			return;
		}

		previewEnd = getCanvasPoint(event);
		drawLines();
	}

	function observeCanvas(canvas: HTMLCanvasElement): void {
		if (observedCanvas === canvas) {
			return;
		}

		resizeObserver?.disconnect();
		observedCanvas = canvas;
		resizeObserver = new ResizeObserver(() => {
			resizeCanvas();
			drawLines();
		});
		resizeObserver.observe(canvas);
		resizeCanvas();
		drawLines();
	}

	function resizeCanvas(): void {
		if (canvasEl === null) {
			return;
		}

		const { width, height } = canvasEl.getBoundingClientRect();
		const nextWidth = Math.max(1, Math.round(width));
		const nextHeight = Math.max(1, Math.round(height));

		if (canvasEl.width === nextWidth && canvasEl.height === nextHeight) {
			return;
		}

		canvasEl.width = nextWidth;
		canvasEl.height = nextHeight;
	}

	function getCanvasPoint(event: MouseEvent): Point {
		const rect = canvasEl?.getBoundingClientRect();

		if (rect === undefined) {
			return { x: 0, y: 0 };
		}

		if (isImageFlipped === true) {
			return {
				x: rect.right - event.clientX,
				y: rect.bottom - event.clientY
			};
		}

		return {
			x: event.clientX - rect.left,
			y: event.clientY - rect.top
		};
	}

	function drawLines(): void {
		if (canvasEl === null) {
			return;
		}

		const context = canvasEl.getContext('2d');

		if (context === null) {
			return;
		}

		context.clearRect(0, 0, canvasEl.width, canvasEl.height);
		context.strokeStyle = '#00e5ff';
		context.lineWidth = 2;
		context.lineCap = 'round';

		for (const line of cameraLines) {
			context.beginPath();
			context.moveTo(line[0], line[1]);
			context.lineTo(line[2], line[3]);
			context.stroke();
		}

		if (lineStart !== null && previewEnd !== null) {
			context.setLineDash([6, 6]);
			context.beginPath();
			context.moveTo(lineStart.x, lineStart.y);
			context.lineTo(previewEnd.x, previewEnd.y);
			context.stroke();
			context.setLineDash([]);
		}
	}

	function selectAvailableCamera(): void {
		if (cameras.length === 0) {
			selectedCameraId = '';
			return;
		}

		if (selectedCameraId !== '' && cameras.some((camera) => camera.id === selectedCameraId)) {
			return;
		}

		const storedCameraId = readSelectedCameraId();

		if (storedCameraId !== null && cameras.some((camera) => camera.id === storedCameraId)) {
			selectCamera(storedCameraId, false);
			return;
		}

		const onlineCamera = cameras.find((camera) => camera.online === true);

		selectCamera(onlineCamera?.id ?? cameras[0].id, false);
	}

	function selectCamera(cameraId: string, shouldPersist: boolean): void {
		selectedCameraId = cameraId;
		streamError = false;
		mjpegErrorDuringTry = false;
		mjpegFailed = false;
		lineStart = null;
		previewEnd = null;
		stopH264Player();

		if (shouldPersist === true) {
			saveSelectedCameraId(cameraId);
		}
	}

	function loadCameraPreferences(cameraId: string, currentDeviceId: string): void {
		const flipStorageKey = getCameraFlipStorageKey(currentDeviceId, cameraId);

		if (flipStorageKey === null) {
			return;
		}

		isImageFlipped = localStorage.getItem(flipStorageKey) === 'true';
		loadCameraLines(cameraId, currentDeviceId);
	}

	function loadCameraLines(cameraId: string, currentDeviceId: string): void {
		cameraLines = readStoredCameraLines(cameraId, currentDeviceId);
		requestAnimationFrame(() => {
			resizeCanvas();
			drawLines();
		});
	}

	function saveCameraLines(): void {
		if (browser === false) {
			return;
		}

		const storageKey = getCameraLinesStorageKey(deviceId, selectedCameraId);

		if (storageKey === null) {
			return;
		}

		localStorage.setItem(storageKey, JSON.stringify(cameraLines));
	}

	function readStoredCameraLines(cameraId: string, currentDeviceId: string): CameraLine[] {
		if (browser === false) {
			return [];
		}

		const storageKey = getCameraLinesStorageKey(currentDeviceId, cameraId);

		if (storageKey === null) {
			return [];
		}

		const storedLines = localStorage.getItem(storageKey);

		if (storedLines === null) {
			return [];
		}

		try {
			const parsed = JSON.parse(storedLines);

			if (Array.isArray(parsed) === false) {
				return [];
			}

			return parsed as CameraLine[];
		} catch {
			return [];
		}
	}

	function readSelectedCameraId(): string | null {
		if (browser === false || deviceId === '') {
			return null;
		}

		return localStorage.getItem(getSelectedCameraStorageKey(deviceId));
	}

	function saveSelectedCameraId(cameraId: string): void {
		if (browser === false || deviceId === '') {
			return;
		}

		localStorage.setItem(getSelectedCameraStorageKey(deviceId), cameraId);
	}

	function getCameraFlipStorageKey(currentDeviceId: string, cameraId: string): string | null {
		const prefix = getCameraPreferencePrefix(currentDeviceId, cameraId);

		if (prefix === null) {
			return null;
		}

		return `${prefix}.isImageFlipped`;
	}

	function getCameraLinesStorageKey(currentDeviceId: string, cameraId: string): string | null {
		const prefix = getCameraPreferencePrefix(currentDeviceId, cameraId);

		if (prefix === null) {
			return null;
		}

		return `${prefix}.lines`;
	}

	function getCameraPreferencePrefix(currentDeviceId: string, cameraId: string): string | null {
		if (currentDeviceId === '' || cameraId === '') {
			return null;
		}

		return `opshelf.${currentDeviceId}.camera.${cameraId}`;
	}

	function getSelectedCameraStorageKey(currentDeviceId: string): string {
		return `opshelf.${currentDeviceId}.camera`;
	}
</script>

<svelte:document on:visibilitychange={didChangeVisibility} />

<svelte:head>
	<title>{t('Cameras • Openshelf')}</title>
</svelte:head>

{#if loading}
	<p>{t('loading cameras...')}</p>
{:else if statusError !== ''}
	<ErrorMessage message={statusError} />
{:else}
	<div class="scroll-x">
		<table>
			<thead>
				<tr>
					<th colspan="2">{t('camera selection')}</th>
				</tr>
			</thead>
			<tbody>
				{#if cameras.length === 0}
					<tr>
						<td colspan="2">{t('no cameras available')}</td>
					</tr>
				{:else}
					<tr>
						<td>{t('camera')}</td>
						<td>
							<select value={selectedCameraId} on:change={didSelectCamera}>
								{#each cameras as camera}
									<option value={camera.id}
										>{camera.online === false
											? t('{id} ({type}) - offline', { id: camera.id, type: camera.type })
											: `${camera.id} (${camera.type})`}</option
									>
								{/each}
							</select>
						</td>
					</tr>
					{#if selectedCamera !== null}
						<tr>
							<td>{t('codec')}</td>
							<td>{codecLabel}</td>
						</tr>
					{/if}
				{/if}
			</tbody>
		</table>
	</div>

	<div style="height: 1.5em"></div>

	<div class="button-row">
		<button type="button" on:click={loadCameras}>{t('refresh')}</button>
		<button
			type="button"
			class="flip-button"
			class:active={isImageFlipped}
			on:click={didToggleImageFlip}
			aria-pressed={isImageFlipped}>{t('FLIP')}</button
		>
		<button
			type="button"
			class="draw-button"
			class:active={isDrawingMode}
			on:click={didToggleDrawingMode}
			aria-pressed={isDrawingMode}>{t('DRAW')}</button
		>
		<button type="button" on:click={didClearLastLine} disabled={cameraLines.length === 0}>
			{t('clear line')}
		</button>
	</div>

	<div style="height: 1.5em"></div>

	{#if selectedCamera !== null && isCameraOnline === true && streamUrl !== '' && streamError === false && isPageVisible === true}
		<div class="stream-container" class:webcodecs={h264Ready}>
			<canvas
				bind:this={feedCanvasEl}
				class="webcodecs-feed"
				class:flipped={isImageFlipped}
				aria-label={t('camera feed')}
			></canvas>
			{#if h264Ready === false}
				{#key mjpegErrorDuringTry && h264Player === null && h264FailedFor.has(selectedCameraId)}
					<img
						class:flipped={isImageFlipped}
						class:mjpeg-off={mjpegFailed}
						src={streamUrl}
						alt={t('camera feed')}
						on:error={didStreamError}
						on:load={didStreamLoad}
					/>
				{/key}
			{/if}
			<canvas
				bind:this={canvasEl}
				class:drawing={isDrawingMode}
				class:flipped={isImageFlipped}
				on:click={didCanvasClick}
				on:mousemove={didCanvasMouseMove}
				aria-label={t('camera drawing overlay')}
			></canvas>
		</div>
	{/if}
{/if}

<style>
	.button-row {
		display: flex;
		gap: 1.5em;
		align-items: center;
	}

	/* The "on" state is the sunken look: drop the shadow and translate by the
	   shadow offset. No font-weight change, so an active button keeps its width
	   and does not push the following button to the right. */
	.flip-button.active,
	.draw-button.active {
		box-shadow: none;
		transform: translate3d(4px, 4px, 0px);
	}

	.stream-container {
		display: block;
		position: relative;
		width: 100%;
		height: auto;
		aspect-ratio: 16 / 9;
	}

	.stream-container .webcodecs-feed {
		display: none;
	}

	.stream-container.webcodecs .webcodecs-feed {
		display: block;
		width: 100%;
		height: 100%;
		position: relative;
		z-index: 0;
	}

	.stream-container img {
		width: 100%;
		height: 100%;
		display: block;
		position: relative;
		z-index: 0;
	}

	/* Hide the image (and its broken-image icon) once the feed fails to load. */
	.stream-container img.mjpeg-off {
		display: none;
	}

	.stream-container img.flipped,
	.stream-container canvas.flipped {
		transform: rotate(180deg);
	}

	.stream-container canvas {
		position: absolute;
		top: 0;
		left: 0;
		width: 100%;
		height: 100%;
		z-index: 1;
		pointer-events: none;
	}

	.stream-container canvas.drawing {
		cursor: crosshair;
		pointer-events: auto;
	}
</style>

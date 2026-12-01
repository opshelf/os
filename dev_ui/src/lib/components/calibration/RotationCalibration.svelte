<script lang="ts">
	import { onMount } from 'svelte';
	import { browser } from '$app/environment';
	import {
		getRotationAngles,
		rotateToAngle,
		saveRotationAngles,
		type RotationAngles
	} from '$lib/api';
	import ErrorMessage from '$lib/components/ErrorMessage.svelte';
	import StatusMessage from '$lib/components/StatusMessage.svelte';
	import { t } from '$lib/i18n.svelte';

	let angles: RotationAngles | null = null;
	let loading = false;
	let error = '';
	let message = '';
	let isRotating = false;
	let isSaving = false;

	let frontAngle = 0;
	let backAngle = 0;

	onMount(function () {
		if (browser === false) {
			return;
		}
		loadAngles();
	});

	async function loadAngles(): Promise<void> {
		loading = true;
		error = '';

		try {
			angles = await getRotationAngles();
			frontAngle = angles.front;
			backAngle = angles.back;
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to load rotation angles.');
		} finally {
			loading = false;
		}
	}

	// parseFloat of an emptied field is NaN, which the robot clamped to its largest angle.
	function isEnteredAngle(angle: number): boolean {
		if (Number.isFinite(angle) === true) {
			return true;
		}

		message = '';
		error = t('Enter a number for the angle.');
		return false;
	}

	async function didClickRotateFront(): Promise<void> {
		if (isEnteredAngle(frontAngle) === false) {
			return;
		}

		isRotating = true;
		error = '';
		message = '';

		try {
			await rotateToAngle(frontAngle);
			message = t('Rotated to front angle {angle} deg.', { angle: frontAngle });
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to rotate.');
		} finally {
			isRotating = false;
		}
	}

	async function didClickRotateBack(): Promise<void> {
		if (isEnteredAngle(backAngle) === false) {
			return;
		}

		isRotating = true;
		error = '';
		message = '';

		try {
			await rotateToAngle(backAngle);
			message = t('Rotated to back angle {angle} deg.', { angle: backAngle });
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to rotate.');
		} finally {
			isRotating = false;
		}
	}

	async function didClickSave(): Promise<void> {
		if (isEnteredAngle(frontAngle) === false || isEnteredAngle(backAngle) === false) {
			return;
		}

		isSaving = true;
		error = '';
		message = '';

		try {
			await saveRotationAngles(frontAngle, backAngle);
			message = t('Rotation angles saved.');
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to save rotation angles.');
		} finally {
			isSaving = false;
		}
	}

	async function didClickReset(): Promise<void> {
		error = '';
		message = '';

		try {
			angles = await getRotationAngles();
			frontAngle = angles.front;
			backAngle = angles.back;
			message = t('Angles reset from config.');
		} catch (err) {
			error = err instanceof Error ? err.message : t('Failed to reset angles.');
		}
	}

	function didChangeFrontAngle(event: Event): void {
		const target = event.target as HTMLInputElement;

		frontAngle = parseFloat(target.value);
	}

	function didChangeBackAngle(event: Event): void {
		const target = event.target as HTMLInputElement;

		backAngle = parseFloat(target.value);
	}
</script>

<div class="scroll-x">
	<table>
		<thead>
			<tr>
				<th colspan="2">{t('rotation calibration')}</th>
			</tr>
		</thead>
		<tbody>
			{#if loading === true}
				<tr>
					<td colspan="2">{t('loading rotation angles...')}</td>
				</tr>
			{:else if angles !== null}
				<tr>
					<td class="label-cell">{t('rotation angle a (front)')}</td>
					<td>
						<input
							type="number"
							step="0.1"
							value={frontAngle}
							on:change={didChangeFrontAngle}
							disabled={isRotating === true || isSaving === true}
						/>
						<button
							type="button"
							on:click={didClickRotateFront}
							disabled={isRotating === true || isSaving === true}
						>
							{t('rotate')}
						</button>
					</td>
				</tr>
				<tr>
					<td class="label-cell">{t('rotation angle b (back)')}</td>
					<td>
						<input
							type="number"
							step="0.1"
							value={backAngle}
							on:change={didChangeBackAngle}
							disabled={isRotating === true || isSaving === true}
						/>
						<button
							type="button"
							on:click={didClickRotateBack}
							disabled={isRotating === true || isSaving === true}
						>
							{t('rotate')}
						</button>
					</td>
				</tr>
			{/if}
		</tbody>
	</table>
</div>

{#if angles !== null}
	<div class="action-buttons">
		<button
			type="button"
			on:click={didClickReset}
			disabled={isRotating === true || isSaving === true}
		>
			{t('reset')}
		</button>
		<button
			type="button"
			on:click={didClickSave}
			disabled={isRotating === true || isSaving === true}
		>
			{t('save')}
		</button>
	</div>
{/if}

{#if message !== ''}
	<StatusMessage {message} />
{/if}

{#if error !== ''}
	<ErrorMessage message={error} />
{/if}

<style>
	.label-cell {
		white-space: nowrap;
	}

	input[type='number'] {
		width: 5em;
	}

	.action-buttons {
		display: flex;
		gap: 1em;
		margin-top: 1.5em;
	}

	button {
		margin: 0;
	}
</style>

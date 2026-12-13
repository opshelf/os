<script lang="ts">
	import { apiFetch, controlGripper } from '$lib/api';
	import { robotStatus } from '$lib/stores';
	import { createToastSource, postToast } from '$lib/toasts';
	import { t } from '$lib/i18n.svelte';

	// After a restart or a power-rail cycle with a tray possibly on the tool, the backend leaves
	// the gripper unactivated: activating it strokes the fingers. Release activates and opens with
	// the operator holding the tray; Recover (or a full home) then activates with empty fingers.
	const isPending = $derived($robotStatus?.gripper_activation_pending === true);
	const isTrayOnTool = $derived($robotStatus?.tray_on_tool === true);
	const commandName = $derived($robotStatus?.current_command?.command);
	const isResetting = $derived(commandName === 'recover' || commandName === 'home');

	let isBusy = $state(false);
	const source = createToastSource('status');

	async function run(action: () => Promise<unknown>, failure: string): Promise<void> {
		if (isBusy === true) {
			return;
		}
		isBusy = true;
		try {
			await action();
		} catch (err) {
			postToast('error', err instanceof Error ? err.message : failure);
		} finally {
			isBusy = false;
		}
	}

	// Without the lost axes a recover does not clear needs-home.
	function recover(): Promise<unknown> {
		const axes = $robotStatus?.needs_home_axes ?? [];
		return apiFetch('/robot/commands', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(axes.length > 0 ? { command: 'recover', axes } : { command: 'recover' })
		});
	}

	$effect(() => {
		if (isPending === false || isResetting === true) {
			source.report('', { persistent: true });
			return;
		}
		if (isTrayOnTool === true) {
			source.report(
				t('The gripper may still hold a tray: hold it, then press release; the fingers move for a few seconds.'),
				{
					key: 'gripper-activation:release',
					persistent: true,
					actions: [
						{
							label: 'release',
							disabled: isBusy,
							onClick: () => run(() => controlGripper('release'), t('Failed to release gripper.'))
						}
					]
				}
			);
			return;
		}
		source.report(t('Take any tray off the tool, then press recover.'), {
			key: 'gripper-activation:recover',
			persistent: true,
			actions: [
				{
					label: 'RECOVER',
					disabled: isBusy,
					onClick: () => run(recover, t('Recover command failed.'))
				}
			]
		});
	});

	$effect(() => () => source.release());
</script>

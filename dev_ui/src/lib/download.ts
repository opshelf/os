// Save `data` from the browser as a JSON file named `<stem>-<UTC time>.json`.
export function downloadJson(stem: string, data: unknown): void {
	const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
	const url = URL.createObjectURL(blob);
	const link = document.createElement('a');
	const stamp = new Date().toISOString().replaceAll(':', '-').slice(0, 19);
	link.href = url;
	link.download = `${stem}-${stamp}.json`;
	link.click();
	URL.revokeObjectURL(url);
}

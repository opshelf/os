// Remote stop: a software stop for a supervisor away from the machine. Not an emergency stop.
// The socket is opened ahead of time so a press costs one frame on an open connection; the
// HTTP route is the fallback when the socket is down or does not answer in time. The socket is
// never supervised here: a reload or a throttled background tab must not stop the robot.
import { apiFetch, buildAuthenticatedWsUrl } from './api';
import { ensureValidToken, isAuthenticated } from './auth';

const ACK_TIMEOUT_MS = 300;
// Keeps proxies (relay nginx, tunnel gateway) from closing an idle socket.
const KEEPALIVE_MS = 15000;
const RECONNECT_MAX_MS = 5000;

let socket: WebSocket | null = null;
let ackWaiters: Array<(acked: boolean) => void> = [];

function settleAcks(acked: boolean): void {
	const waiters = ackWaiters;
	ackWaiters = [];
	for (const resolve of waiters) {
		resolve(acked);
	}
}

/** Keep the remote stop socket open until the returned function is called. */
export function connectRemoteStop(): () => void {
	let closed = false;
	let retryMs = 500;
	let retryTimer: ReturnType<typeof setTimeout> | null = null;
	let keepalive: ReturnType<typeof setInterval> | null = null;

	async function open(): Promise<void> {
		if (closed) {
			return;
		}
		if (isAuthenticated()) {
			// The token is checked once, at connect; refresh it so a reconnect is not refused.
			await ensureValidToken().catch(() => undefined);
		}
		if (closed) {
			return;
		}
		const ws = new WebSocket(buildAuthenticatedWsUrl('/robot/remote-stop/ws'));
		socket = ws;
		ws.onopen = () => {
			retryMs = 500;
			keepalive = setInterval(() => {
				if (ws.readyState === WebSocket.OPEN) {
					ws.send(JSON.stringify({ type: 'heartbeat' }));
				}
			}, KEEPALIVE_MS);
		};
		ws.onmessage = (event) => {
			try {
				const data = JSON.parse(String(event.data)) as { type?: string };
				if (data.type === 'stopped') {
					settleAcks(true);
				} else if (data.type === 'error') {
					settleAcks(false);
				}
			} catch {
				// not a remote stop message
			}
		};
		ws.onclose = () => {
			if (keepalive !== null) {
				clearInterval(keepalive);
				keepalive = null;
			}
			if (socket === ws) {
				socket = null;
			}
			settleAcks(false);
			if (closed === false) {
				retryTimer = setTimeout(() => void open(), retryMs);
				retryMs = Math.min(retryMs * 2, RECONNECT_MAX_MS);
			}
		};
	}

	void open();

	return () => {
		closed = true;
		if (retryTimer !== null) {
			clearTimeout(retryTimer);
		}
		socket?.close(1000);
		socket = null;
	};
}

function waitForAck(): Promise<boolean> {
	return new Promise((resolve) => {
		const timer = setTimeout(() => {
			ackWaiters = ackWaiters.filter((waiter) => waiter !== done);
			resolve(false);
		}, ACK_TIMEOUT_MS);
		const done = (acked: boolean) => {
			clearTimeout(timer);
			resolve(acked);
		};
		ackWaiters.push(done);
	});
}

/** Stop all motion: over the open socket, else (or without an answer in time) over HTTP. */
export async function pressRemoteStop(): Promise<void> {
	const ws = socket;
	if (ws !== null && ws.readyState === WebSocket.OPEN) {
		const ack = waitForAck();
		ws.send(JSON.stringify({ type: 'stop' }));
		if (await ack) {
			return;
		}
	}
	await apiFetch('/robot/remote-stop', { method: 'POST' });
}

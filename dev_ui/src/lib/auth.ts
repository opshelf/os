import { API_NOT_JSON_MESSAGE, API_UNREACHABLE_MESSAGE, getApiBase } from './api';
import {
	consumeHandoffCookie,
	HANDOFF_COOKIE,
	HANDOFF_SESSION_EXPIRED_MESSAGE,
	parseCookieValue,
	type CookieStore
} from './handoff.ts';

export { HANDOFF_COOKIE, HANDOFF_SESSION_EXPIRED_MESSAGE };

interface TokenResponse {
	access_token: string;
	refresh_token: string;
	token_type: string;
	expires_in: number;
}

let accessToken: string | null = null;
let refreshToken: string | null = null;
let tokenExpiresAt: number | null = null;
let handoffSession = false;

export function getAccessToken(): string | null {
	return accessToken;
}

export function getTokenExpiresAt(): number | null {
	return tokenExpiresAt;
}

export function isAuthenticated(): boolean {
	return accessToken !== null;
}

export function isHandoffSession(): boolean {
	return handoffSession;
}

export class LoginRejectedError extends Error {}

// Sign-in runs outside apiFetch (which would retry it on 401), so it guards the same
// failures: a dropped network and a body that is not the API's JSON.
async function postAuth(path: string, body: unknown): Promise<Response> {
	try {
		return await fetch(`${getApiBase()}${path}`, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body)
		});
	} catch {
		throw new Error(API_UNREACHABLE_MESSAGE);
	}
}

async function readTokens(response: Response, path: string): Promise<TokenResponse> {
	try {
		return (await response.json()) as TokenResponse;
	} catch {
		throw new Error(API_NOT_JSON_MESSAGE);
	}
}

export async function login(email: string, pin: string): Promise<void> {
	const response = await postAuth('/auth/login/json', { email, pin });

	if (response.status === 401) {
		throw new LoginRejectedError('The developer sign-in was rejected.');
	}

	if (response.ok === false) {
		throw new Error('Developer sign-in failed.');
	}

	const data = await readTokens(response, '/auth/login/json');

	accessToken = data.access_token;
	refreshToken = data.refresh_token;
	tokenExpiresAt = Date.now() + data.expires_in * 1000;
	handoffSession = false;
}

export async function refreshAccessToken(): Promise<void> {
	if (refreshToken === null) {
		throw new Error('No session to refresh. Sign in again.');
	}

	const response = await postAuth('/auth/refresh', { refresh_token: refreshToken });

	if (response.ok === false) {
		accessToken = null;
		refreshToken = null;
		tokenExpiresAt = null;
		throw new Error('The session could not be refreshed.');
	}

	const data = await readTokens(response, '/auth/refresh');

	accessToken = data.access_token;
	tokenExpiresAt = Date.now() + data.expires_in * 1000;
}

export async function ensureValidToken(): Promise<string> {
	if (accessToken === null) {
		throw new Error('Not signed in.');
	}

	if (tokenExpiresAt !== null && Date.now() > tokenExpiresAt - 60000) {
		await refreshAccessToken();
	}

	return accessToken;
}

export function logout(): void {
	accessToken = null;
	refreshToken = null;
	tokenExpiresAt = null;
}

const DEVELOPER_EMAIL = 'developer@opshelf.com';
const DEVELOPER_PIN_COOKIE = 'opshelf_developer_pin';

function browserCookieStore(): CookieStore | null {
	if (typeof document === 'undefined') {
		return null;
	}
	return {
		read: () => document.cookie,
		write: (cookie: string) => {
			document.cookie = cookie;
		}
	};
}

// Consume a one-shot access-token cookie written by the on-device kiosk (:8888)
// before navigating to the dev UI (:8080). No refresh token is handed off, so the
// session lasts at most the remaining lifetime of the kiosk access token.
export function consumeHandoff(cookies: CookieStore | null = browserCookieStore()): boolean {
	if (cookies === null) {
		return false;
	}

	const handoff = consumeHandoffCookie(cookies);
	if (handoff === null) {
		return false;
	}

	accessToken = handoff.token;
	refreshToken = null;
	tokenExpiresAt = handoff.expiresAt;
	handoffSession = true;
	return true;
}

// The relay serving dev.opshelf.com sets the developer PIN as a cookie, so the PIN
// never lives in this public repository and the UI never asks for it. Without the
// cookie (a development or mock device reached directly) the API serves the
// developer user without a token, so there is nothing to sign in to.
export function developerPin(): string | null {
	if (typeof document === 'undefined') {
		return null;
	}
	return parseCookieValue(document.cookie, DEVELOPER_PIN_COOKIE);
}

let developerSignIn: Promise<void> | null = null;

async function signInAsDeveloper(): Promise<void> {
	const pin = developerPin();
	if (pin === null) {
		throw new Error('The developer PIN cookie is missing. Open the dev UI through the relay.');
	}
	await login(DEVELOPER_EMAIL, pin);
}

// The api client, the status stream, and the layout all sign in on demand, so
// concurrent callers share one attempt.
export function loginAsDeveloper(): Promise<void> {
	if (developerSignIn === null) {
		developerSignIn = signInAsDeveloper().finally(() => {
			developerSignIn = null;
		});
	}
	return developerSignIn;
}

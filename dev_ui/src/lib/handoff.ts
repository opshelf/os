export const HANDOFF_COOKIE = 'opshelf_dev_handoff';
export const HANDOFF_SESSION_EXPIRED_MESSAGE =
	'Session expired — reopen the developer UI from the kiosk.';

export interface CookieStore {
	read(): string;
	write(cookie: string): void;
}

export interface ConsumedHandoff {
	token: string;
	expiresAt: number | null;
}

export function parseCookieValue(cookieHeader: string, name: string): string | null {
	for (const part of cookieHeader.split(';')) {
		const [cookieName, ...rest] = part.trim().split('=');
		if (cookieName === name) {
			try {
				const value = decodeURIComponent(rest.join('='));
				return value === '' ? null : value;
			} catch {
				return null;
			}
		}
	}
	return null;
}

export function hasCookieName(cookieHeader: string, name: string): boolean {
	for (const part of cookieHeader.split(';')) {
		const [cookieName] = part.trim().split('=');
		if (cookieName === name) {
			return true;
		}
	}
	return false;
}

export function buildClearCookieHeader(name: string): string {
	return `${name}=; Path=/; Max-Age=0; SameSite=Lax`;
}

export function parseJwtExpiryMs(token: string): number | null {
	try {
		const parts = token.split('.');
		if (parts.length !== 3) {
			return null;
		}

		const normalized = parts[1].replace(/-/g, '+').replace(/_/g, '/');
		const padded = normalized.padEnd(normalized.length + ((4 - (normalized.length % 4)) % 4), '=');
		const json =
			typeof atob === 'function'
				? atob(padded)
				: Buffer.from(padded, 'base64').toString('utf8');
		const payload = JSON.parse(json) as { exp?: unknown };

		if (typeof payload.exp !== 'number' || Number.isFinite(payload.exp) === false) {
			return null;
		}

		return payload.exp * 1000;
	} catch {
		return null;
	}
}

export function consumeHandoffCookie(cookies: CookieStore): ConsumedHandoff | null {
	const header = cookies.read();
	if (hasCookieName(header, HANDOFF_COOKIE) === false) {
		return null;
	}

	const token = parseCookieValue(header, HANDOFF_COOKIE);
	// Always clear immediately so the cookie is single-use even if malformed or empty.
	cookies.write(buildClearCookieHeader(HANDOFF_COOKIE));

	if (token === null) {
		return null;
	}

	return {
		token,
		expiresAt: parseJwtExpiryMs(token)
	};
}

export function isLocalKioskHost(hostname: string): boolean {
	return ['localhost', '127.0.0.1', '[::1]'].includes(hostname);
}

export function shouldTreatUnauthorizedAsHandoffExpired(options: {
	hasHandoffSession: boolean;
	hasDeveloperPin: boolean;
	hostname: string;
}): boolean {
	if (options.hasHandoffSession === true) {
		return true;
	}

	return options.hasDeveloperPin === false && isLocalKioskHost(options.hostname) === true;
}

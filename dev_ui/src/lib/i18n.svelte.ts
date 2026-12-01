// Operator language is chosen once at load from the Cloudflare Access identity, never from a
// visible control: accounts on the assembly-line domain read Chinese, everyone else English.
// Accept-Language is deliberately never consulted: the Chinese Windows installs on the line
// report en-US. Strings built outside a render (thrown errors, reported conditions) hold the
// language they were built in.

import { browser } from '$app/environment';
import { langForEmail, translate, translateError, type Lang, type Params } from './i18n/messages';

const ACCESS_COOKIE = 'CF_Authorization';

// Access keeps the identity in CF_Authorization; HttpOnly is off by default, so the static SPA can
// read the email claim. The claim is not verified here — it only chooses copy, while every API call
// is still verified by the tunnel gateway.
function accessEmail(): string | null {
	const match = document.cookie.match(new RegExp(`(?:^|; )${ACCESS_COOKIE}=([^;]*)`));

	if (match === null) {
		return null;
	}

	try {
		const payload = match[1].split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
		const bytes = Uint8Array.from(atob(payload), (char) => char.charCodeAt(0));
		const claims = JSON.parse(new TextDecoder().decode(bytes)) as { email?: unknown };

		return typeof claims.email === 'string' ? claims.email : null;
	} catch {
		return null;
	}
}

function initialLang(): Lang {
	if (browser === false) {
		return 'en';
	}

	const lang = langForEmail(accessEmail());
	document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';

	return lang;
}

const lang: Lang = initialLang();

/** Operator-facing UI text. The English source is the key; Chinese wins when translated. */
export function t(text: string, params?: Params): string {
	return translate(text, lang, params);
}

/** A robot API error: the Chinese line for the code, else the backend's English sentence. */
export function errorText(
	code: string | undefined,
	fallback: string,
	params?: Params
): string {
	return translateError(code, fallback, lang, params);
}

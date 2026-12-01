// Reactive language state. Components call t() in markup; reading the state inside t() makes the
// render reactive, so the header toggle re-renders every wrapped string without a reload.
// Strings built outside a render (thrown errors, reported conditions) hold the language they were
// built in; the toast stack re-translates on render, and toasts already on screen are stale by
// design once the language changes.

import { browser } from '$app/environment';
import { LANG_COOKIE, interpolate, resolveLang, translate, translateError, type Lang, type Params } from './i18n/messages';

function readCookie(name: string): string | null {
	const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
	return match?.[1] ?? null;
}

function writeCookie(lang: Lang): void {
	document.cookie = `${LANG_COOKIE}=${lang}; Path=/; Max-Age=31536000; SameSite=Lax`;
	document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
}

function initialLang(): Lang {
	if (browser === false) {
		return 'en';
	}

	// ?lang=zh from the fleet dashboard pins the choice in the cookie, exactly like the fleet
	// dashboard's own toggle; afterwards navigation inside the UI needs no parameter.
	const param = new URLSearchParams(location.search).get('lang');
	const lang = resolveLang(param, readCookie(LANG_COOKIE));

	if (param === 'en' || param === 'zh') {
		writeCookie(lang);
	} else {
		document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
	}

	return lang;
}

let lang: Lang = $state(initialLang());

export function getLang(): Lang {
	return lang;
}

export function setLang(next: Lang): void {
	lang = next;

	if (browser === true) {
		writeCookie(next);
	}
}

/** Operator-facing UI text. The English source is the key; Chinese wins when translated. */
export function t(text: string, params?: Params): string {
	return translate(text, lang, params);
}

/** A robot API error sentence: the Chinese line for its stable code, else the backend message. */
export function errorText(code: string | undefined, fallback: string): string {
	return translateError(code, fallback, lang);
}

export { interpolate, LANG_COOKIE };
export type { Lang };

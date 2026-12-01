// Translation lookup for the developer UI, the same shape as the fleet create page: plain string
// tables, no library. English source strings are the keys, so every string the app already shows
// in English renders unchanged until a Chinese entry exists for it; the zh/ fragments only ever
// add Chinese. Robot API errors localize by the exact backend sentence in zh/errors.ts ZH_BACKEND;
// the code-keyed ZH_ERRORS lines are only a fallback when the backend sends no message, and an
// unknown sentence stays the backend's own English.

import { zhCommon } from './zh/common.ts';
import { zhNav } from './zh/nav.ts';
import { zhStatus } from './zh/status.ts';
import { zhMotors } from './zh/motors.ts';
import { zhCamera } from './zh/camera.ts';
import { zhConfig } from './zh/config.ts';
import { zhStorage } from './zh/storage.ts';
import { zhCalibrationA } from './zh/calibration-a.ts';
import { zhCalibrationB } from './zh/calibration-b.ts';
import { zhScaleSizer } from './zh/scale-sizer.ts';
import { zhTools } from './zh/tools.ts';
import { ZH_BACKEND, ZH_ERRORS } from './zh/errors.ts';

export type Lang = 'en' | 'zh';

/** Accounts whose engineers work in Chinese. Matches the fleet dashboard's ZH_EMAIL_DOMAINS default. */
export const ZH_EMAIL_DOMAINS = ['szbuilder.com'];

// Fragment order fixes nothing (English keys never collide across areas with different copy),
// it only keeps the merged table stable for tests. Single source for ZH_TEXT and the duplicate-key test.
export const ZH_FRAGMENTS: Record<string, Record<string, string>> = {
	common: zhCommon,
	nav: zhNav,
	status: zhStatus,
	motors: zhMotors,
	camera: zhCamera,
	config: zhConfig,
	storage: zhStorage,
	'calibration-a': zhCalibrationA,
	'calibration-b': zhCalibrationB,
	'scale-sizer': zhScaleSizer,
	tools: zhTools
};

export const ZH_TEXT: Record<string, string> = Object.assign({}, ...Object.values(ZH_FRAGMENTS), ZH_BACKEND);

export type Params = Record<string, string | number>;

/** The default language for an Access identity: Chinese for the assembly-line domain, else English. */
export function langForEmail(email: string | null | undefined): Lang {
	const at = (email ?? '').lastIndexOf('@');
	const domain = at === -1 ? '' : (email as string).slice(at + 1).toLowerCase();

	return ZH_EMAIL_DOMAINS.some((d) => domain === d || domain.endsWith(`.${d}`)) ? 'zh' : 'en';
}

export function interpolate(template: string, params?: Params): string {
	if (params === undefined) {
		return template;
	}

	return template.replace(/\{(\w+)\}/g, (match, key: string) =>
		key in params ? String(params[key]) : match
	);
}

export function translate(text: string, lang: Lang, params?: Params): string {
	const localized = lang === 'zh' ? ZH_TEXT[text] : undefined;
	return interpolate(localized ?? text, params);
}

export function translateError(code: string | undefined, fallback: string, lang: Lang): string {
	if (lang !== 'zh') {
		return fallback;
	}
	// A specific backend sentence outranks the code's generic line: only an exact known sentence
	// translates, otherwise the English sentence stays rather than losing its detail.
	if (fallback !== '') {
		return ZH_BACKEND[fallback] ?? fallback;
	}
	return (code !== undefined ? ZH_ERRORS[code] : undefined) ?? fallback;
}

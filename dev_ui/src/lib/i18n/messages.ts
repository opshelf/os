// Translation lookup for the developer UI, the same shape as the fleet create page: plain string
// tables, no library. English source strings are the keys, so every string the app already shows
// in English renders unchanged until a Chinese entry exists for it; the zh/ fragments only ever
// add Chinese. Robot API errors localize through their stable code: translateError() renders
// zh/errors.ts ZH_ERRORS[code] with interpolated params, then the backend's English message, and
// only as a last resort ZH_BACKEND[Sentence] for servers that send no code.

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
import { zhCherryPicker } from './zh/cherry-picker.ts';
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
	tools: zhTools,
	'cherry-picker': zhCherryPicker
};

export const ZH_TEXT: Record<string, string> = Object.assign({}, ...Object.values(ZH_FRAGMENTS), ZH_BACKEND);

export type Params = Record<string, string | number>;

/** The default language for an Access identity: Chinese for the assembly-line domain, else English. */
export function langForEmail(email: string | null | undefined): Lang {
	const at = (email ?? '').lastIndexOf('@');
	const domain = at === -1 ? '' : (email as string).slice(at + 1).toLowerCase();

	return ZH_EMAIL_DOMAINS.some((d) => domain === d || domain.endsWith(`.${d}`)) ? 'zh' : 'en';
}

// Params that name a glossary term rather than operator data. Everything else (an SSID,
// a barcode, an item name) is a value and must reach the sentence untouched.
const GLOSSARY_PARAM_KEYS = new Set(['field', 'name']);

export function interpolate(template: string, params?: Params, lang?: Lang): string {
	if (params === undefined) {
		return template;
	}

	return template.replace(/\{(\w+)\}/g, (match, key: string) => {
		if (key in params === false) {
			return match;
		}
		const value = String(params[key]);
		// A field or part name is an English glossary key, not a value: the sentence it fills
		// must read in one language, or Chinese ends up with "shelf number不能为负".
		return lang === 'zh' && GLOSSARY_PARAM_KEYS.has(key) ? (ZH_TEXT[value] ?? value) : value;
	});
}

export function translate(text: string, lang: Lang, params?: Params): string {
	const localized = lang === 'zh' ? ZH_TEXT[text] : undefined;
	return interpolate(localized ?? text, params, lang);
}

export function translateError(
	code: string | undefined,
	fallback: string,
	lang: Lang,
	params?: Params
): string {
	if (lang !== 'zh') {
		return interpolate(fallback, params, lang);
	}
	// The code names the sentence and params carry its values, so a backend change of wording
	// cannot break the translation; the English sentence is the fallback for an unknown code.
	const line = code !== undefined ? ZH_ERRORS[code] : undefined;
	if (line !== undefined) {
		const cause = interpolate(line, params, lang);
		// A motion failure composes what the operator was doing in front of the cause; both are
		// codes, so both sentences render in Chinese instead of only the generic cause.
		const actionCode = typeof params?.action_code === 'string' ? params.action_code : undefined;
		const action = actionCode !== undefined ? ZH_ERRORS[actionCode] : undefined;
		return action !== undefined ? `${interpolate(action, params, lang)} ${cause}` : cause;
	}
	return ZH_BACKEND[fallback] ?? interpolate(fallback, params, lang);
}

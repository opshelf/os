// Lookup semantics for the translation tables: node tests/i18n.test.mjs
import {
	ZH_FRAGMENTS,
	ZH_TEXT,
	interpolate,
	langForEmail,
	translate,
	translateError
} from '../src/lib/i18n/messages.ts';

const out = [];
const check = (label, ok) => out.push(`${ok ? 'PASS' : 'FAIL'} ${label}`);

check(
	'assembly-line domain reads Chinese, case-insensitively',
	langForEmail('line3@szbuilder.com') === 'zh' &&
		langForEmail('QA@SZBUILDER.COM') === 'zh' &&
		langForEmail('qa@sz.szbuilder.com') === 'zh'
);
check(
	'every other identity reads English',
	langForEmail('eng@opshelf.com') === 'en' &&
		langForEmail('notszbuilder@evil.example') === 'en' &&
		langForEmail('szbuilder.com@evil.example') === 'en'
);
check('missing identity reads English', langForEmail(null) === 'en' && langForEmail('') === 'en' && langForEmail('no-at') === 'en');

check('untranslated text falls back to English', translate('A string nobody translated', 'zh') === 'A string nobody translated');
check('English ignores the table', translate('The device API did not answer. Check that the device is online.', 'en').startsWith('The device API'));
check('interpolation works in English', interpolate('Cycle {done} of {total}', { done: 2, total: 9 }) === 'Cycle 2 of 9');
check('unknown placeholders stay', interpolate('Keep {missing}', { other: 1 }) === 'Keep {missing}');
check('translate interpolates the fallback', translate('Nothing covers {x}', 'zh', { x: 5 }) === 'Nothing covers 5');
check(
	'glossary field names translate',
	translate('Enter a {field} greater than zero.', 'zh', { field: 'shelf number' }).includes('货架号')
);
check(
	'operator data is never translated',
	translate('The device connected to {ssid}.', 'zh', { ssid: 'camera' }).includes('camera')
);

const knownSentence = 'A cycle test is already running.';
const knownZh = translateError('any_code', knownSentence, 'zh');
check('exact known backend sentence translates in zh', knownZh !== knownSentence && /[\u4e00-\u9fff]/.test(knownZh));
check('known sentence stays English for en', translateError('any_code', knownSentence, 'en') === knownSentence);
check(
	'a known code translates even when the sentence is unknown',
	translateError('robot_crashed', 'A trial speed cannot exceed the configured Y speed.', 'zh') !==
		'A trial speed cannot exceed the configured Y speed.'
);
const emptyHit = translateError('robot_crashed', '', 'zh');
check('empty message with a known code yields the code zh line', /[\u4e00-\u9fff]/.test(emptyHit));
check('empty message stays empty for en', translateError('robot_crashed', '', 'en') === '');
check('unknown code falls back to the backend message', translateError('brand_new_code', 'backend sentence', 'zh') === 'backend sentence');

const interpolated = translateError('barcode_too_long', 'That barcode is longer than 64 characters.', 'zh', {
	max: 64
});
check('code line interpolates params', interpolated.includes('64') && !interpolated.includes('{max}'), interpolated);
const composed = translateError(
	'motor_fault',
	'The tool could not retract. A motor stalled. Retry the move.',
	'zh',
	{ action_code: 'tool_retract_failed' }
);
check(
	'action_code renders the leading sentence too',
	composed.startsWith(translateError('tool_retract_failed', '', 'zh')) &&
		composed.endsWith(translateError('motor_fault', '', 'zh')),
	composed
);

const tables = [{ ZH_TEXT }, await import('../src/lib/i18n/zh/errors.ts')];
for (const mod of tables) {
	for (const [name, table] of Object.entries(mod)) {
		const bad = Object.entries(table).filter(([key, value]) => {
			if (typeof value !== 'string' || value.trim() === '') {
				return true;
			}
			if (name === 'ZH_ERRORS') {
				// Codes carry no sentence, so the placeholder check lives in the parity test.
				return false;
			}
			const keyHoles = (key.match(/\{\w+\}/g) ?? []).sort().join();
			const valueHoles = (value.match(/\{\w+\}/g) ?? []).sort().join();
			return keyHoles !== valueHoles;
		});
		check(`${name}: all entries non-empty with matching {placeholders}`, bad.length === 0);
	}
}

// Each English key lives in exactly one fragment: a later duplicate would silently win.
const owners = new Map();
for (const [name, table] of Object.entries(ZH_FRAGMENTS)) {
	for (const key of Object.keys(table)) {
		owners.set(key, [...(owners.get(key) ?? []), name]);
	}
}
for (const key of Object.keys((await import('../src/lib/i18n/zh/errors.ts')).ZH_BACKEND)) {
	if (owners.has(key)) {
		owners.set(key, [...owners.get(key), 'errors']);
	}
}
const duplicated = [...owners].filter(([, names]) => names.length > 1).map(([key, names]) => `${key} (${names.join(', ')})`);
check(`no key appears in two fragments${duplicated.length ? `: ${duplicated.join('; ')}` : ''}`, duplicated.length === 0);

console.log(out.join('\n'));
if (out.some((line) => line.startsWith('FAIL'))) {
	process.exitCode = 1;
}

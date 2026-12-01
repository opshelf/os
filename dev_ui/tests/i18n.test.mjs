// Lookup semantics for the translation tables: node tests/i18n.test.mjs
import {
	interpolate,
	parseLang,
	resolveLang,
	translate,
	translateError
} from '../src/lib/i18n/messages.ts';

const out = [];
const check = (label, ok) => out.push(`${ok ? 'PASS' : 'FAIL'} ${label}`);

check('parseLang accepts only en/zh', parseLang('en') === 'en' && parseLang('zh') === 'zh' && parseLang('de') === null);
check('param outranks cookie', resolveLang('en', 'zh') === 'en' && resolveLang('zh', 'en') === 'zh');
check('cookie wins without param', resolveLang(null, 'zh') === 'zh');
check('default is English', resolveLang(null, null) === 'en' && resolveLang('de', 'de') === 'en');

check('untranslated text falls back to English', translate('A string nobody translated', 'zh') === 'A string nobody translated');
check('English ignores the table', translate('The device API did not answer. Check that the device is online.', 'en').startsWith('The device API'));
check('interpolation works in English', interpolate('Cycle {done} of {total}', { done: 2, total: 9 }) === 'Cycle 2 of 9');
check('unknown placeholders stay', interpolate('Keep {missing}', { other: 1 }) === 'Keep {missing}');
check('translate interpolates the fallback', translate('Nothing covers {x}', 'zh', { x: 5 }) === 'Nothing covers 5');

const hit = translateError('robot_crashed', 'fallback sentence', 'zh');
check('known code translates in zh', hit !== 'fallback sentence' && !hit.startsWith('The robot stopped on a fault'));
check('known code keeps English for en', translateError('robot_crashed', 'fallback sentence', 'en') === 'fallback sentence');
check('unknown code falls back to the backend message', translateError('brand_new_code', 'backend sentence', 'zh') === 'backend sentence');

const tables = [await import('../src/lib/i18n/zh/errors.ts')];
for (const mod of tables) {
	for (const [name, table] of Object.entries(mod)) {
		const bad = Object.entries(table).filter(([key, value]) => {
			if (typeof value !== 'string' || value.trim() === '') {
				return true;
			}
			const keyHoles = (key.match(/\{\w+\}/g) ?? []).sort().join();
			const valueHoles = (value.match(/\{\w+\}/g) ?? []).sort().join();
			return keyHoles !== valueHoles;
		});
		check(`${name}: all entries non-empty with matching {placeholders}`, bad.length === 0);
	}
}

console.log(out.join('\n'));
if (out.some((line) => line.startsWith('FAIL'))) {
	process.exitCode = 1;
}

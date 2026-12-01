// Backend/zh parity for the error tables: node tests/error-messages.test.mjs
// The fixture is generated from the backend registry (scripts/dump-error-messages.py), so a
// code or sentence added there without Chinese copy fails here instead of drifting silently.
import { readFileSync } from 'node:fs';
import { ZH_BACKEND, ZH_ERRORS } from '../src/lib/i18n/zh/errors.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/error-messages.json', import.meta.url), 'utf8'));
const out = [];
const check = (label, ok) => out.push(`${ok ? 'PASS' : 'FAIL'} ${label}`);

const holes = (text) => (text.match(/\{\w+\}/g) ?? []).sort().join();

const missing = Object.keys(fixture).filter((code) => !(code in ZH_ERRORS));
check(`every backend code has zh copy${missing.length ? `: ${missing.join(', ')}` : ''}`, missing.length === 0);

const stale = Object.keys(ZH_ERRORS).filter((code) => !(code in fixture));
check(`no zh line outlives its backend code${stale.length ? `: ${stale.join(', ')}` : ''}`, stale.length === 0);

const mismatched = Object.entries(ZH_ERRORS)
	.filter(([code, line]) => code in fixture && holes(fixture[code]) !== holes(line))
	.map(([code]) => code);
check(`zh placeholders match the backend sentence${mismatched.length ? `: ${mismatched.join(', ')}` : ''}`, mismatched.length === 0);

const sentences = new Set(Object.values(fixture));
const orphaned = Object.keys(ZH_BACKEND).filter((sentence) => !sentences.has(sentence));
check(`no sentence line outlives the backend registry${orphaned.length ? `: ${orphaned.join('; ')}` : ''}`, orphaned.length === 0);

console.log(out.join('\n'));
if (out.some((line) => line.startsWith('FAIL'))) {
	process.exitCode = 1;
}

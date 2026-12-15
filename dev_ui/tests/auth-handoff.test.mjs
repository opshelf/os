// Kiosk-to-dev_ui session handoff cookie & 401 expiry rules: node tests/auth-handoff.test.mjs
import { get } from 'svelte/store';
import {
	buildClearCookieHeader,
	consumeHandoffCookie,
	HANDOFF_COOKIE,
	HANDOFF_SESSION_EXPIRED_MESSAGE,
	parseCookieValue,
	parseJwtExpiryMs,
	shouldTreatUnauthorizedAsHandoffExpired
} from '../src/lib/handoff.ts';
import { translate } from '../src/lib/i18n/messages.ts';
import { postToast, toasts } from '../src/lib/toasts.ts';

const out = [];
const check = (label, ok) => out.push(`${ok ? 'PASS' : 'FAIL'} ${label}`);

function makeJwt(payload) {
	const encode = (obj) => Buffer.from(JSON.stringify(obj), 'utf8').toString('base64url');
	return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(payload)}.sig_part-1`;
}

// Payload crafted to include base64url `-` / `_` characters in addition to numeric `exp`.
const expSeconds = 1900000123;
const jwt = makeJwt({ sub: '42', email: 'op@example.com', note: '???>>>~~~', exp: expSeconds });

let cookieHeader = `other=1; ${HANDOFF_COOKIE}=${encodeURIComponent(jwt)}; theme=dark`;
const writes = [];
const store = {
	read: () => cookieHeader,
	write: (value) => {
		writes.push(value);
		if (value.includes('Max-Age=0')) {
			cookieHeader = 'other=1; theme=dark';
		}
	}
};

const consumed = consumeHandoffCookie(store);
check(
	'consumeHandoffCookie reads the JWT, decodes base64url exp, and clears the cookie immediately',
	consumed !== null &&
		consumed.token === jwt &&
		consumed.expiresAt === expSeconds * 1000 &&
		writes.length === 1 &&
		writes[0] === buildClearCookieHeader(HANDOFF_COOKIE) &&
		writes[0].includes('Max-Age=0') &&
		writes[0].includes('Path=/') &&
		parseCookieValue(cookieHeader, HANDOFF_COOKIE) === null
);

const secondReadWritesBefore = writes.length;
const secondConsumed = consumeHandoffCookie(store);
check(
	'consumeHandoffCookie returns null and does not write when the cookie is absent',
	secondConsumed === null && writes.length === secondReadWritesBefore
);

const emptyWrites = [];
const emptyConsumed = consumeHandoffCookie({
	read: () => `${HANDOFF_COOKIE}=`,
	write: (value) => emptyWrites.push(value)
});
check(
	'consumeHandoffCookie still clears an empty handoff cookie and returns null',
	emptyConsumed === null && emptyWrites.length === 1 && emptyWrites[0].includes('Max-Age=0')
);

check(
	'parseJwtExpiryMs returns null for malformed tokens or missing exp',
	parseJwtExpiryMs('not-a-jwt') === null && parseJwtExpiryMs(makeJwt({ sub: '1' })) === null
);

check(
	'401 expiry treats handoff sessions and unauthenticated localhost as kiosk-reopen, keeping relay intact',
	shouldTreatUnauthorizedAsHandoffExpired({
		hasHandoffSession: true,
		hasDeveloperPin: false,
		hostname: 'localhost'
	}) === true &&
		shouldTreatUnauthorizedAsHandoffExpired({
			hasHandoffSession: false,
			hasDeveloperPin: false,
			hostname: 'localhost'
		}) === true &&
		shouldTreatUnauthorizedAsHandoffExpired({
			hasHandoffSession: false,
			hasDeveloperPin: true,
			hostname: 'localhost'
		}) === false &&
		shouldTreatUnauthorizedAsHandoffExpired({
			hasHandoffSession: false,
			hasDeveloperPin: false,
			hostname: 'dev.opshelf.com'
		}) === false
);

const zhExpired = translate(HANDOFF_SESSION_EXPIRED_MESSAGE, 'zh');
postToast('error', zhExpired);
postToast('error', zhExpired);
check(
	'expiry toast translates to Chinese and deduplicates repeated 401s into one toast',
	zhExpired !== HANDOFF_SESSION_EXPIRED_MESSAGE &&
		/[\u4e00-\u9fff]/.test(zhExpired) &&
		get(toasts).filter((toast) => toast.message === zhExpired).length === 1
);

console.log(out.join('\n'));
console.log(out.some((line) => line.startsWith('FAIL')) ? 'RESULT: failures' : 'RESULT: all pass');
process.exitCode = out.some((line) => line.startsWith('FAIL')) ? 1 : 0;

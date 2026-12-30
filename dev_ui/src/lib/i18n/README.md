# dev_ui localization

English source strings stay in the components and are the lookup keys. Chinese entries live in
`zh/*.ts` fragments; anything missing in Chinese renders in English. There is no English table.

```ts
import { t } from '$lib/i18n.svelte';

// markup
<p>{t('Home the robot before calibration movement.')}</p>
<input placeholder={t('Wi-Fi password')} aria-label={t('Cell size')} />
<button>{t('Save')}</button>

// interpolation: build the template with {name} placeholders, never glue translated fragments
{t('Cycle test {done} of {total} cells done', { done, total })}
```

`errorText()` is the one entry point for backend errors: it renders the sentence of
`detail.code` from `zh/errors.ts` ZH_ERRORS with `params` interpolated, and falls back to the
backend's English `message`, then to ZH_BACKEND's keyed sentence. Robot API errors are wired
centrally in `api.ts`, so components keep showing `err.message` and need no wrapping for them.

## What to wrap

- Markup text nodes, `title`, `placeholder`, `aria-label`, `alt`, `<svelte:head><title>`.
- Button/label/option/tab text, table headers, badges.
- Literal sentences the component itself passes to `postToast(...)`, `source.report(...)`,
  `alert(...)`/`confirm(...)`, or renders as inline validation copy.
- Validation/help text built in lib helpers.

## What NOT to wrap

- `console.log` / Sentry payloads, toast `key:` ids, CSS classes, API paths and query params.
- Strings compared against backend state values (`status === 'busy'`) or used as map/data keys.
- Backend-originated text: `err.message` from api.ts is localized centrally. Status payloads, command results and SSE events carry a sentence next to its code (`status.error` with `status.error_code`, `formatFailure(...)` with `formatFailureCode(...)`), so render them with `errorText(code, sentence)`, never with bare `t()` on the sentence.
- Dynamic data: device ids, motor names, cell coordinates.

## Fragment contract

- `messages.ts` spreads the `zh/*.ts` fragments into one table in the order listed there; a key
  defined in two fragments is silently won by the later one, so keep each English string in exactly one.
- Keys must be the exact English template used in `t(...)`, including `{placeholders}`.
  A value must contain exactly the same placeholder set as its key; `tests/i18n.test.mjs` enforces this.
- One entry per unique English string; no duplicates.
- Clarified keys (homographs whose bare English would render the wrong sense): `clear alarm` (motors), `clear line` (camera), `start cell` (cycle test field, vs the Start button), `reset changes` (revert form edits, vs robot `reset`).

## Chinese style (Simplified, factory floor)

- Imperative, terse, no 你/您 padding. Keep unexplained technical tokens in ASCII: API, IO box,
  Wi-Fi, USB, IP, CAS, PIN, token.
- Glossary, fixed across the whole UI:
  robot 机器人 · motor 电机 · axis 轴 · home/homing 回零 · reset 复位 · alarm 报警 ·
  cell 仓位 · shelf 货架 · bin 料箱 · tray 托盘 · gripper 夹爪 · fridge door 冷藏门 · fridge 冷藏柜 ·
  calibration 校准 · cycle test 循环测试 · quick test 快速测试 · storage layout 存储布局 ·
  barcode 条码 · item 物品 · chemical 化学品 · sizer 尺寸测量仪 · scale 电子秤 ·
  scanner 扫码枪 · printer 标签打印机 · camera 摄像头 · power rail 电源轨 ·
  emergency stop 急停 · safety guard 安全光栅 · config 配置 · store 存入 · retrieve 取出 ·
  Save 保存 · Cancel 取消 · Retry 重试 · Close 关闭 · Back 返回 · Delete 删除 ·
  Start 开始 · Stop 停止 · Pause 暂停 · Resume 继续 · Ready 就绪 · Busy 忙碌 ·
  Failed 失败 · OK 确定 · Yes 是 · No 否

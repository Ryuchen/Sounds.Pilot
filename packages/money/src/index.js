/**
 * 领航（Pilot）共享金额工具（纯 JS 实现，配套 index.d.ts 提供类型）。
 *
 * 为什么是 .js 而不是 .ts：
 * - 本包被 Taro（webpack5）与 Vite 同时消费。Taro 的 TS/babel loader 只覆盖各
 *   app 的 sourceRoot（`apps/*\/src`），包目录下的 `.ts` 源码会直接撞上没有
 *   loader 的 webpack，类型注解被当成语法错误（ModuleParseError）。
 * - 写成不带类型注解的 ESM `.js`，webpack / Vite / esbuild 都能原生解析，
 *   零构建步骤、零 loader 配置。类型信息由同目录的 `index.d.ts` 提供。
 *
 * 金额口径（与后端完全一致）：
 * - 店币接口金额使用内部整数。旧记录每店币 10 单位，百分位记录每店币 100 单位。
 * - 带单位的记录按该单位换算。未标单位的既有接口仍按十分位。
 *
 * 调用方约定：
 * - 从后端拿到 / 传给后端的金额一律是「内部账务单位」整数。
 * - 页面展示用 formatPilotCoin，表单从原账务单位精确回填时用 toCoin。
 * - 百分位表单用 parseCoinAmount 严格读取输入。按十分位的现有表单可用 toRawAmount。
 * - 人民币实付、手续费凭证使用分，用 parseRmbFen / formatRmbFen 处理。
 */

/**
 * 1 浪花对应的内部账务单位数量。
 * @type {number}
 */
export const COIN_UNIT = 10;
export const HUNDREDTH_COIN_UNIT = 100;
export const RMB_TO_COIN_RATE = 10;
export const LEGACY_AMOUNT_LIMIT = 2147483647;

/** 店币文本 → 指定单位的账务整数。拒绝超出精度的输入。 */
export function parseCoinAmount(coins, units = COIN_UNIT) {
  const text = coins.trim();
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(text)) return 0;
  const [whole, fraction = ''] = text.split('.');
  const digits = units === HUNDREDTH_COIN_UNIT ? 2 : 1;
  if (fraction.length > digits) return 0;
  const amount = Number(whole + fraction.padEnd(digits, '0'));
  return Number.isSafeInteger(amount) ? amount : 0;
}

/** 人民币元文本 → 人民币分；与浪花/账务单位的汇率独立，不接受隐式舍入。 */
function exactRmbFen(yuan) {
  const text = String(yuan == null ? '' : yuan);
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(text)) return null;
  const [whole, fraction = ''] = text.split('.');
  const fen = Number(whole + fraction.padEnd(2, '0'));
  return Number.isSafeInteger(fen) ? fen : null;
}

export function parseRmbFen(yuan) {
  return exactRmbFen(yuan) ?? 0;
}

/** 人民币分整数 → 人民币元，两位小数；不经过浪花换算。 */
export function formatRmbFen(fen) {
  const value = Number(fen == null ? 0 : fen);
  if (!Number.isSafeInteger(value)) return '0.00';
  const digits = String(Math.abs(value)).padStart(3, '0');
  return (value < 0 ? '-' : '') + digits.slice(0, -2) + '.' + digits.slice(-2);
}

/** 人民币元 → 内部账务单位；仅用于人工收款确认的输入边界。 */
export function rmbToRawAmount(yuan) {
  // 1 元 = 10 店币 = 100 个旧记账单位，恰好与分一一对应。
  const amount = exactRmbFen(yuan);
  if (amount === null || amount > LEGACY_AMOUNT_LIMIT) {
    throw new RangeError('请填写有效的人民币金额，最多保留两位小数，且不能超过 21474836.47 元');
  }
  return amount;
}

/** 内部账务单位 → 人民币元展示，供人工收款、打款核对。 */
export function formatRmb(amount, units = COIN_UNIT) {
  return (toCoin(amount, units) / RMB_TO_COIN_RATE).toFixed(2);
}

/**
 * 内部账务单位 → 浪花（浮点）。
 *
 * @param {number | null | undefined} amount 内部账务单位整数；非法输入按 0 处理。
 * @returns {number} 浪花数值。
 */
export function toCoin(amount, units = COIN_UNIT) {
  const value = Number(amount == null ? 0 : amount);
  if (!Number.isFinite(value)) return 0;
  return value / units;
}

/**
 * 浪花 → 内部账务单位（四舍五入取整）。
 *
 * @param {number | string | null | undefined} coins 用户输入的浪花数值（字符串或数字均可）；非法输入按 0 处理。
 * @returns {number} 内部账务单位整数。
 */
export function toRawAmount(coins) {
  const value = Number(coins);
  if (!Number.isFinite(value)) return 0;
  return Math.round(value * COIN_UNIT);
}

/**
 * 内部账务单位 → 浪花展示字符串。
 * 向下取整到整数店币并使用千分位（如 13206 → "1,320"）。
 *
 * @param {number | null | undefined} amount 内部账务单位整数。
 * @returns {string} 用于展示的浪花字符串。
 */
export function formatPilotCoin(amount, units = COIN_UNIT) {
  const wholeCoins = Math.floor(toCoin(amount, units));
  return (wholeCoins || 0).toLocaleString('en-US');
}

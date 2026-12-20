/**
 * 领航（Pilot）共享金额工具的类型声明（运行时实现见同目录 index.js）。
 *
 * 店币金额使用整数。转换时传入记录所属单位，每店币 10 或 100。
 */

/** 1 浪花对应的内部账务单位数量。 */
export declare const COIN_UNIT: 10;
export declare const HUNDREDTH_COIN_UNIT: 100;
export type CoinUnitsPerCoin = typeof COIN_UNIT | typeof HUNDREDTH_COIN_UNIT;
export declare const RMB_TO_COIN_RATE: number;
export declare const LEGACY_AMOUNT_LIMIT: 2147483647;
export declare function parseCoinAmount(coins: string, units?: CoinUnitsPerCoin): number;
/** 人民币元文本转人民币分；仅接受非负、最多两位小数，非法或不安全整数返回 0。 */
export declare function parseRmbFen(yuan: number | string | null | undefined): number;
/** 人民币分整数显示为两位小数的元；不使用浪花汇率。 */
export declare function formatRmbFen(fen: number | null | undefined): string;
/** 人工收款确认按分精确转换。格式错误、超过两位小数或超出旧账本范围时抛出 RangeError。 */
export declare function rmbToRawAmount(yuan: number | string | null | undefined): number;
export declare function formatRmb(amount: number | null | undefined, units?: CoinUnitsPerCoin): string;

/**
 * 内部账务单位 → 浪花（浮点）。
 * @param amount 内部账务单位整数；非法输入按 0 处理。
 */
export declare function toCoin(amount: number | null | undefined, units?: CoinUnitsPerCoin): number;

/**
 * 浪花 → 内部账务单位（四舍五入取整）。
 * @param coins 用户输入的浪花数值（字符串或数字均可）；非法输入按 0 处理。
 */
export declare function toRawAmount(coins: number | string | null | undefined): number;

/**
 * 内部账务单位 → 浪花展示字符串。
 * 向下取整到整数店币并使用千分位（如 13206 → "1,320"）。
 */
export declare function formatPilotCoin(amount: number | null | undefined, units?: CoinUnitsPerCoin): string;

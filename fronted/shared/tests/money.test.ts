import test from "node:test";
import assert from "node:assert/strict";
import { LEGACY_AMOUNT_LIMIT, formatPilotCoin, formatRmb, formatRmbFen, parseCoinAmount, toCoin, toRawAmount } from "@pilot/money";

test("store coin displays floor signed amounts after calculating the total", () => {
  assert.equal(formatPilotCoin(0), "0");
  assert.equal(formatPilotCoin(-0), "0");
  assert.equal(formatPilotCoin(13200), "1,320");
  assert.equal(formatPilotCoin(125), "12");
  assert.equal(formatPilotCoin(-125), "-13");
  assert.equal(formatPilotCoin(-13206), "-1,321");
  assert.equal(formatPilotCoin(2024), "202");
  assert.equal(formatPilotCoin(336), "33");
  assert.equal(formatPilotCoin(6 + 6), "1");
  assert.equal(formatPilotCoin(Number.NaN), "0");
});

test("money input and RMB presentation keep their existing units", () => {
  assert.equal(toRawAmount("132.1"), 1321);
  assert.equal(toRawAmount(String(toCoin(12345))), 12345);
  assert.equal(formatRmb(13200), "132.00");
  assert.equal(formatRmbFen(13200), "132.00");
});

test("hundredth coin inputs are exact and values display in whole coins", () => {
  assert.equal(parseCoinAmount("1000.09", 100), 100009);
  assert.equal(parseCoinAmount("1000.09"), 0);
  assert.equal(parseCoinAmount("1000.009", 100), 0);
  assert.equal(formatPilotCoin(100009, 100), "1,000");
  assert.equal(formatPilotCoin(-100009, 100), "-1,001");
});

test("LEGACY_AMOUNT_LIMIT matches signed 32-bit max integer", () => {
  assert.equal(LEGACY_AMOUNT_LIMIT, 2147483647);
});

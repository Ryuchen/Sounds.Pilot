import test from 'node:test';
import assert from 'node:assert/strict';
import { LEGACY_AMOUNT_LIMIT, parseRmbFen, rmbToRawAmount } from './src/index.js';

test('人工收款精确到分，非法格式不能作为零元或四舍五入提交', () => {
  assert.equal(rmbToRawAmount('0.00'), 0);
  assert.equal(rmbToRawAmount('400.01'), 40001);
  assert.equal(rmbToRawAmount('21474836.47'), LEGACY_AMOUNT_LIMIT);
  for (const invalid of ['400.005', '400.009', '4e2', '21474836.48', '-1', '', null, undefined]) {
    assert.throws(() => rmbToRawAmount(invalid), RangeError);
  }
  assert.equal(parseRmbFen('400.009'), 0);
});

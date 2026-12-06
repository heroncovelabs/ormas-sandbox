'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');

function clamp(...args) {
  const r = spawnSync(process.execPath, ['src/clamp.cjs', ...args], {encoding: 'utf8'});
  return {returncode: r.status, output: (r.stdout || '') + (r.stderr || '')};
}

test('clamps a value above the range', () => {
  const r = clamp('5', '0', '3');
  assert.equal(r.returncode, 0);
  assert.equal(r.output.trim(), '3');
});
test('clamps a value below the range', () => {
  const r = clamp('-4', '0', '3');
  assert.equal(r.returncode, 0);
  assert.equal(r.output.trim(), '0');
});
test('keeps a value inside the range', () => {
  const r = clamp('2', '0', '3');
  assert.equal(r.returncode, 0);
  assert.equal(r.output.trim(), '2');
});
test('rejects a non-number', () => {
  const r = clamp('x', '0', '3');
  assert.equal(r.returncode, 2);
  assert.equal(r.output.trim(), 'invalid');
});

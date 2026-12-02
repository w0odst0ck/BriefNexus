import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import { DEFAULT_DOWNLOAD_DIR } from './constants.ts';
import { DEFAULT_SETTINGS, normalizeDir, sanitizeSettings } from './settings.ts';

test('normalizeDir accepts and normalizes relative folders', () => {
  assert.equal(normalizeDir('x-media'), 'x-media/');
  assert.equal(normalizeDir('my/pics'), 'my/pics/');
  assert.equal(normalizeDir('  pics  '), 'pics/');
  assert.equal(normalizeDir('pics//'), 'pics/');
  assert.equal(normalizeDir('pics\\sub'), 'pics/sub/');
});

test('normalizeDir rejects empty, absolute, traversal, and reserved paths', () => {
  assert.equal(normalizeDir(''), null);
  assert.equal(normalizeDir('   '), null);
  assert.equal(normalizeDir('/abs'), null);
  assert.equal(normalizeDir('\\abs'), null);
  assert.equal(normalizeDir('C:\\foo'), null);
  assert.equal(normalizeDir('a/../../b'), null);
  assert.equal(normalizeDir('a:b'), null);
  assert.equal(normalizeDir('a*b'), null);
  assert.equal(normalizeDir('a?b'), null);
  assert.equal(normalizeDir('a"b'), null);
  assert.equal(normalizeDir('a<b'), null);
  assert.equal(normalizeDir('a>b'), null);
  assert.equal(normalizeDir('a|b'), null);
  assert.equal(normalizeDir('a'.repeat(150)), null);
});

test('sanitizeSettings falls back to defaults for unusable input', () => {
  assert.deepEqual(sanitizeSettings(null), DEFAULT_SETTINGS);
  assert.deepEqual(sanitizeSettings(undefined), DEFAULT_SETTINGS);
  assert.deepEqual(sanitizeSettings('pics'), DEFAULT_SETTINGS);
  assert.deepEqual(sanitizeSettings([]), DEFAULT_SETTINGS);
  assert.deepEqual(sanitizeSettings({ downloadDir: '/abs' }), DEFAULT_SETTINGS);
  assert.deepEqual(sanitizeSettings({ downloadDir: 42 }), DEFAULT_SETTINGS);
});

test('sanitizeSettings normalizes a valid folder', () => {
  assert.deepEqual(sanitizeSettings({ downloadDir: 'pics' }), { downloadDir: 'pics/' });
});

test('default settings point at the default download folder', () => {
  assert.equal(DEFAULT_SETTINGS.downloadDir, `${DEFAULT_DOWNLOAD_DIR}/`);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import '../scripts/domutils-compat.mjs';

// Load Cheerio after the same preload as web-ext. A clean lint result alone
// doesn't exercise both selector engines used by the HTML scanner.
const require = createRequire(import.meta.url);
for (const mode of ['require', 'import']) {
  test(`lint can select scripts in HTML via Cheerio (${mode})`, async () => {
    const {load} = mode === 'require' ? require('cheerio') : await import('cheerio');
    const $ = load('<head><script src="first.js"></script><script src="last.js"></script></head>');
    assert.equal($('head > script[src]').length, 2);
    assert.equal($('script[src]:last').attr('src'), 'last.js');
    assert.equal($('script').filter('[src="last.js"], :first').length, 2);
  });
}

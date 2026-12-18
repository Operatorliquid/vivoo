'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { offlinePage, wantsPage } = require('../src/offline-page.cjs');

test('the window gets a page that tries again; the dashboard calls get a plain error', () => {
  assert.equal(wantsPage({ method: 'GET', headers: { 'sec-fetch-dest': 'document', accept: 'text/html' } }), true);
  assert.equal(wantsPage({ method: 'GET', headers: { accept: 'text/html,application/xhtml+xml' } }), true);
  assert.equal(wantsPage({ method: 'GET', headers: { 'sec-fetch-dest': 'empty', accept: '*/*' } }), false);
  assert.equal(wantsPage({ method: 'GET', headers: { 'sec-fetch-dest': 'script' } }), false);
  assert.equal(wantsPage({ method: 'POST', headers: { accept: 'text/html' } }), false);
  assert.equal(wantsPage({ headers: { accept: 'application/json' } }), false);
});

test('the page reloads itself and says a match being recorded goes on', () => {
  const page = offlinePage(5);
  assert.match(page, /location\.reload\(\)/);
  assert.match(page, /5000/);
  assert.match(page, /sigue grabando en esta computadora/);
  assert.match(offlinePage(0), /1000/);
});

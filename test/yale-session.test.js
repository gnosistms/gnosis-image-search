const assert = require('node:assert/strict');
const { EventEmitter, once } = require('node:events');
const test = require('node:test');
const { startYaleSession } = require('../electron/yale-session');

const ORIGIN = 'https://lux.collections.yale.edu';

async function fixture(t, fetchFromYale) {
  const windows = new EventEmitter();
  let onResponseStarted;
  let contentsId = 0;
  const browserSession = Object.assign(new EventEmitter(), {
    fetch: fetchFromYale,
    webRequest: {
      onResponseStarted(_filter, listener) { onResponseStarted = listener; }
    },
    setPermissionCheckHandler() {},
    setPermissionRequestHandler() {}
  });
  const bridge = await startYaleSession(browserSession, options => {
    assert.equal(options.webPreferences.session, browserSession);
    const window = Object.assign(new EventEmitter(), {
      webContents: Object.assign(new EventEmitter(), { id: ++contentsId, setWindowOpenHandler() {} }),
      isVisible() { return this.visible === true; },
      show() { this.visible = true; },
      focus() {},
      destroy() { this.emit('closed'); },
      async loadURL(url) {
        windows.emit('opened', this, url);
      }
    });
    return window;
  });
  t.after(() => bridge.close());
  const { SEARCH_YALE_SESSION_KEY: key, SEARCH_YALE_SESSION_PORT: port } = bridge.environment;
  return {
    windows,
    navigate: (window, statusCode, responseHeaders = {}) => onResponseStarted({
      webContentsId: window.webContents.id, resourceType: 'mainFrame', statusCode, responseHeaders
    }),
    lookup: (url, token = key) => fetch(`http://127.0.0.1:${port}/catalogue?${new URLSearchParams({ url })}`, {
      headers: { Authorization: `Bearer ${token}` }
    })
  };
}

test('Yale shares a single human check across simultaneous and later catalogue requests', { timeout: 5000 }, async t => {
  let verified = false;
  let challengeCount = 0;
  let bothChallenged;
  const challenges = new Promise(resolve => { bothChallenged = resolve; });
  const { windows, lookup, navigate } = await fixture(t, (url, options) => {
    assert.equal(options.credentials, 'include');
    if (verified) return Response.json({ url });
    if (++challengeCount === 2) bothChallenged();
    return new Response(null, { status: 405, headers: { 'x-amzn-waf-action': 'captcha' } });
  });
  const opened = once(windows, 'opened');
  let openedCount = 0;
  windows.on('opened', () => { openedCount += 1; });
  const firstUrl = `${ORIGIN}/api/search/item?q=portrait`;
  const secondUrl = `${ORIGIN}/api/search/item?q=landscape`;
  const first = lookup(firstUrl);
  const second = lookup(secondUrl);
  const [window, verificationUrl] = await opened;
  await challenges;
  navigate(window, 405, { 'X-Amzn-Waf-Action': ['captcha'] });
  assert.equal(window.isVisible(), true);
  verified = true;
  window.webContents.emit('did-navigate', {}, verificationUrl, 200);
  assert.deepEqual(await (await first).json(), { url: firstUrl });
  assert.deepEqual(await (await second).json(), { url: secondUrl });

  const recordUrl = `${ORIGIN}/data/object/123`;
  assert.deepEqual(await (await lookup(recordUrl)).json(), { url: recordUrl });
  assert.equal(openedCount, 1);
});

test('A closed verification window returns the Yale challenge, and a later request can try again', { timeout: 5000 }, async t => {
  let verified = false;
  const { windows, lookup } = await fixture(t, () => verified
    ? Response.json({ orderedItems: [] })
    : new Response(null, { status: 202, headers: { 'x-amzn-waf-action': 'challenge' } }));
  const url = `${ORIGIN}/api/search/item?q=portrait`;
  const opened = once(windows, 'opened');
  const first = lookup(url);
  const [window] = await opened;
  window.destroy();
  const challenged = await first;
  assert.equal(challenged.status, 202);
  assert.equal(challenged.headers.get('x-amzn-waf-action'), 'challenge');

  const reopened = once(windows, 'opened');
  const retry = lookup(url);
  const [nextWindow] = await reopened;
  verified = true;
  nextWindow.webContents.emit('did-navigate', {}, url, 200);
  assert.deepEqual(await (await retry).json(), { orderedItems: [] });
});

test('A silent Yale challenge that reaches a refusal stays hidden and returns HTTP 403', { timeout: 5000 }, async t => {
  const { windows, lookup, navigate } = await fixture(t, () =>
    new Response(null, { status: 202, headers: { 'x-amzn-waf-action': 'challenge' } }));
  const opened = once(windows, 'opened');
  const request = lookup(`${ORIGIN}/api/search/item?q=portrait`);
  const [window] = await opened;
  navigate(window, 202, { 'X-Amzn-Waf-Action': ['challenge'] });
  navigate(window, 403);
  assert.equal(window.isVisible(), false);
  const response = await request;
  assert.equal(response.status, 403);
  assert.equal(response.headers.get('x-amzn-waf-action'), null);
});

test('The bridge requires its local key, accepts only catalogue URLs, and preserves a plain Yale refusal', async t => {
  const calls = [];
  const { windows, lookup } = await fixture(t, url => {
    calls.push(url);
    return new Response(null, { status: 403 });
  });
  windows.on('opened', () => assert.fail('A plain access refusal should not prompt for verification'));
  const url = `${ORIGIN}/api/search/item?q=portrait`;
  assert.equal((await lookup(url, 'incorrect')).status, 403);
  assert.equal((await lookup('https://example.test/api/search/item')).status, 400);
  assert.equal((await lookup(`${ORIGIN}/`)).status, 400);
  assert.equal((await lookup(url)).status, 403);
  assert.deepEqual(calls, [url]);
});

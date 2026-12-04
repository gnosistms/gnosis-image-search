const { randomBytes, timingSafeEqual } = require('node:crypto');
const { once } = require('node:events');
const http = require('node:http');

const YALE_ORIGIN = 'https://lux.collections.yale.edu';
const YALE_PARTITION = 'persist:yale-lux';
const REQUEST_TIMEOUT_MS = 12_000;
const VERIFICATION_TIMEOUT_MS = 75_000;

function catalogueUrl(value) {
  const url = URL.parse(value);
  if (!url || url.origin !== YALE_ORIGIN || url.username || url.password) return null;
  return url.pathname === '/api/search/item' || url.pathname.startsWith('/data/') ? url : null;
}

function verificationAction(readHeader) {
  const action = readHeader('x-amzn-waf-action');
  if (action === 'challenge' || action === 'captcha') return action;
  return readHeader('cf-mitigated') === 'challenge' ? 'captcha' : '';
}

function requiresVerification(headers) {
  return Boolean(verificationAction(name => headers.get(name)));
}

async function startYaleSession(browserSession, createWindow) {
  const key = randomBytes(32).toString('hex');
  const authorization = Buffer.from(`Bearer ${key}`);
  const requests = new Set();
  let verificationWindow = null;
  let lastVerification = null;

  browserSession.setPermissionCheckHandler(() => false);
  browserSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  browserSession.on('will-download', event => event.preventDefault());

  function verify(url) {
    const window = createWindow({
      width: 780,
      height: 620,
      title: 'Verify Yale LUX to continue',
      show: false,
      webPreferences: {
        session: browserSession,
        nodeIntegration: false,
        contextIsolation: true,
        sandbox: true
      }
    });
    verificationWindow = window;
    // The original URL is a normal browser navigation, so Yale serves its own check.
    lastVerification = new Promise(resolve => {
      let status = null;
      const finish = code => {
        status = code;
        window.destroy();
      };
      const expire = setTimeout(() => window.destroy(), VERIFICATION_TIMEOUT_MS);
      window.once('closed', () => {
        clearTimeout(expire);
        browserSession.webRequest.onResponseStarted(null);
        verificationWindow = null;
        resolve(status);
      });
      const contentsId = window.webContents.id;
      browserSession.webRequest.onResponseStarted({ urls: [`${YALE_ORIGIN}/*`] }, details => {
        if (details.webContentsId !== contentsId || details.resourceType !== 'mainFrame') return;
        const headers = Object.entries(details.responseHeaders || {});
        const action = verificationAction(name =>
          headers.find(([key]) => key.toLowerCase() === name)?.[1]?.[0]);
        // AWS's 202 challenge runs in the browser. A CAPTCHA needs the user.
        if (action === 'captcha' && !window.isVisible()) {
          window.show();
          window.focus();
        }
        if (!action && details.statusCode >= 400) finish(details.statusCode);
      });
      window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
      window.webContents.on('page-title-updated', event => event.preventDefault());
      const restrictNavigation = (event, destination) => {
        if (URL.parse(event.url ?? destination)?.origin === YALE_ORIGIN) return;
        event.preventDefault();
        window.destroy();
      };
      window.webContents.on('will-navigate', restrictNavigation);
      window.webContents.on('will-redirect', (event, destination, _inPlace, mainFrame) => {
        if (event.isMainFrame ?? mainFrame) restrictNavigation(event, destination);
      });
      window.webContents.on('did-navigate', (_event, destination, navigationStatus) => {
        if (navigationStatus === 200 && catalogueUrl(destination)) finish(navigationStatus);
      });
      window.loadURL(url.href).catch(error => {
        // The check can replace the original navigation while it is loading.
        if (!window.isDestroyed() && !String(error).includes('ERR_ABORTED')) window.destroy();
      });
    });
    return lastVerification;
  }

  async function fetchCatalogue(url, signal) {
    const previousVerification = lastVerification;
    const windowWasOpen = Boolean(verificationWindow);
    const fetchFromYale = () => browserSession.fetch(url.href, {
      headers: { Accept: 'application/json' },
      cache: 'no-store',
      credentials: 'include',
      redirect: 'error',
      signal: AbortSignal.any([signal, AbortSignal.timeout(REQUEST_TIMEOUT_MS)])
    });
    const upstream = await fetchFromYale();
    if (!requiresVerification(upstream.headers)) return upstream;
    signal.throwIfAborted();
    // Reuse a check that ran while this response was in flight, including its result.
    const verification = verificationWindow || windowWasOpen || lastVerification !== previousVerification
      ? lastVerification : verify(url);
    const status = await verification;
    if (status === null) return upstream;
    await upstream.body?.cancel().catch(() => {});
    signal.throwIfAborted();
    if (status !== 200) return new Response(null, { status });
    return fetchFromYale();
  }

  const server = http.createServer(async (request, response) => {
    const provided = Buffer.from(request.headers.authorization || '');
    if (provided.length !== authorization.length || !timingSafeEqual(provided, authorization)) {
      response.writeHead(403).end();
      return;
    }
    const route = URL.parse(request.url, 'http://127.0.0.1');
    const url = catalogueUrl(route?.searchParams.get('url'));
    if (request.method !== 'GET' || route?.pathname !== '/catalogue' || !url) {
      response.writeHead(400).end();
      return;
    }

    const controller = new AbortController();
    requests.add(controller);
    response.once('close', () => {
      controller.abort();
      requests.delete(controller);
      if (!requests.size) verificationWindow?.destroy();
    });
    try {
      const upstream = await fetchCatalogue(url, controller.signal);
      if (response.destroyed) return;
      const headers = { 'Cache-Control': 'no-store' };
      for (const name of ['x-amzn-waf-action', 'cf-mitigated']) {
        if (upstream.headers.has(name)) headers[name] = upstream.headers.get(name);
      }
      if (!upstream.ok || requiresVerification(upstream.headers)) {
        upstream.body?.cancel().catch(() => {});
        response.writeHead(upstream.status, headers).end();
        return;
      }
      const body = Buffer.from(await upstream.arrayBuffer());
      response.writeHead(upstream.status, { ...headers, 'Content-Type': 'application/json' }).end(body);
    } catch (error) {
      if (!response.destroyed) response.writeHead(error.name === 'TimeoutError' ? 504 : 502).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  server.unref();
  return {
    environment: {
      SEARCH_YALE_SESSION_PORT: String(server.address().port),
      SEARCH_YALE_SESSION_KEY: key
    },
    close() {
      server.close();
      server.closeAllConnections();
      verificationWindow?.destroy();
    }
  };
}

module.exports = { YALE_PARTITION, startYaleSession };

// SSR smoke test (step 8b-4): starts a fake API and the built SSR server, then checks what a
// server render sends for a healthy API, a 429, a timeout and the static About page.
// Run after `npm run build`: node scripts/ssr-smoke.mjs
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import vm from 'node:vm';
import { setTimeout as sleep } from 'node:timers/promises';

const API_PORT = 4810;
const SSR_PORT = 4811;
const NORMAL = 'public, s-maxage=300, stale-while-revalidate=600';
const DEGRADED = 'public, s-maxage=30';

const STATS = {
  window_events: 480,
  flagged: 7,
  flag_rate: 0.0146,
  by_reason: {},
  rule_hits: {},
  score_buckets: [],
  first_occurred_at: '2026-01-15T10:00:00Z',
  last_occurred_at: '2026-01-15T11:59:00Z',
  invalid_scored: 0,
  scored_gaps: 0,
  demo_limit_reached: false,
  simulated_time: true,
  pass: 1,
};
const MODEL = {
  version: 'smoke',
  threshold: 0.573,
  n_estimators: 200,
  max_samples: 256,
  seed: 1,
  feature_schema_hash: 'x',
  train_start: '2026-01-01',
  validation_start: '2026-01-31',
  test_start: '2026-02-14',
  test_end: '2026-03-05',
  offline_metrics: {
    source: 'smoke',
    threshold: '0.573',
    setup: 'smoke',
    test_events: 1000,
    test_fraud_events: 10,
    prevalence: 0.01,
    model_average_precision: 0.8,
    rows: [{ signal: 'combined', alerts: 14, alert_rate: 0.014, precision: 0.64, recall: 0.84 }],
    note: 'Synthetic data.',
  },
  metrics_note: '',
};

// The fake API: `mode` decides how /api/v1/* answers; every request and upgrade is counted.
let mode = 'ok';
const hits = { stats: 0, model: 0, alerts: 0, upgrades: 0 };
const api = http.createServer(async (req, res) => {
  const path = new URL(req.url, 'http://x').pathname;
  const key = path.split('/').pop();
  if (key in hits) hits[key] += 1;
  if (mode === 'slow') await sleep(2500);
  if (mode === '429') {
    res.writeHead(429).end('budget');
    return;
  }
  const body = key === 'stats' ? STATS : key === 'model' ? MODEL : { count: 0, events: [] };
  res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(body));
});
api.on('upgrade', (_req, socket) => {
  hits.upgrades += 1;
  socket.destroy();
});
await new Promise((resolve) => api.listen(API_PORT, '127.0.0.1', resolve));

const ssr = spawn(process.execPath, ['dist/web/server/server.mjs'], {
  env: { ...process.env, PORT: String(SSR_PORT), FRAUDSVC_API_URL: `http://127.0.0.1:${API_PORT}` },
  stdio: ['ignore', 'inherit', 'inherit'],
});

const results = [];
function check(label, ok, detail = '') {
  results.push(ok);
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? `  (${detail})` : ''}`);
}

async function get(path, port = SSR_PORT) {
  const started = Date.now();
  const res = await fetch(`http://localhost:${port}${path}`);
  return { res, html: await res.text(), ms: Date.now() - started };
}

function inlineScriptsHashed(html, csp) {
  const bodies = [...html.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)]
    .filter(([, attrs]) => !/\ssrc=/.test(attrs) && !/type="application\/json"/.test(attrs))
    .map(([, , body]) => body);
  const missing = bodies.filter(
    (b) => !csp.includes(`'sha256-${createHash('sha256').update(b).digest('base64')}'`),
  );
  return { count: bodies.length, missing: missing.length };
}

try {
  for (let i = 0; i < 50; i += 1) {
    try {
      await fetch(`http://localhost:${SSR_PORT}/about`);
      break;
    } catch {
      await sleep(200);
    }
  }

  // 1. A healthy API: stats and model in the HTML, the normal cache, the security headers.
  mode = 'ok';
  let { res, html } = await get('/');
  const csp = res.headers.get('content-security-policy') ?? '';
  check(
    'healthy: 200 and rendered on the server',
    res.status === 200 && html.includes('ng-server-context="ssr"'),
  );
  check('healthy: the stats are in the HTML', html.includes('>480<') && html.includes('200 trees'));
  // Theme flash (8c-4, seen on the live site): critical-CSS inlining kept only rules matching the
  // server's DOM, which has no data-theme, and loaded the full sheet after first paint, so a saved
  // dark choice painted light first. The global sheet must block rendering, and carry the dark rules.
  const sheets = [...html.matchAll(/<link[^>]*rel="stylesheet"[^>]*>/g)].map(([tag]) => tag);
  const sheet = sheets.find((tag) => /href="styles-[^"]+\.css"/.test(tag)) ?? '';
  const sheetFile = sheet.match(/href="([^"]+)"/)?.[1] ?? '';
  const sheetCss = sheetFile ? readFileSync(`dist/web/browser/${sheetFile}`, 'utf8') : '';
  check(
    'theme: the global stylesheet loads before first paint, not deferred',
    sheet !== '' && !/media="print"|data-beasties/.test(sheet),
    sheet,
  );
  check(
    'theme: that stylesheet holds the dark theme and the system-dark fallback',
    /\[data-theme=("|')?dark/.test(sheetCss) && sheetCss.includes('prefers-color-scheme:dark'),
  );
  check(
    'healthy: normal cache',
    res.headers.get('cache-control') === NORMAL,
    res.headers.get('cache-control'),
  );
  check('headers: nosniff', res.headers.get('x-content-type-options') === 'nosniff');
  check(
    'headers: referrer policy',
    res.headers.get('referrer-policy') === 'strict-origin-when-cross-origin',
  );
  check('headers: no x-powered-by', res.headers.get('x-powered-by') === null);
  check("CSP: frame-ancestors 'none'", csp.includes("frame-ancestors 'none'"));
  check(
    'CSP: connect-src is the site and the API only',
    /connect-src 'self' http:\/\/127\.0\.0\.1:4810 ws:\/\/127\.0\.0\.1:4810(;|$)/.test(csp),
    csp.match(/connect-src[^;]*/)?.[0],
  );
  check("CSP: no 'unsafe-inline' for scripts", !/script-src[^;]*'unsafe-inline'/.test(csp));
  const scripts = inlineScriptsHashed(html, csp);
  check(
    'CSP: every inline script is allowed by its hash',
    scripts.count > 0 && scripts.missing === 0,
    `${scripts.count} inline scripts`,
  );
  // The theme script runs before first paint: it applies a saved choice, and survives storage
  // that throws (privacy modes, some embedded browsers), falling back to the system setting.
  const themeScript = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map(([, body]) => body)
    .find((body) => body.includes('fraudsvc-theme'));
  const runTheme = (localStorage) => {
    const attrs = {};
    const document = { documentElement: { setAttribute: (k, v) => (attrs[k] = v) } };
    vm.runInNewContext(themeScript ?? 'throw new Error("no theme script")', {
      localStorage,
      document,
    });
    return attrs['data-theme'] ?? null;
  };
  let blocked;
  try {
    blocked = runTheme({
      getItem: () => {
        throw new Error('SecurityError');
      },
    });
  } catch (error) {
    blocked = `threw ${error.message}`;
  }
  check(
    'theme script: applies a saved choice, survives blocked storage',
    runTheme({ getItem: () => 'dark' }) === 'dark' && blocked === null,
    `blocked storage: ${blocked}`,
  );
  check(
    "model card: the results table's column names are in the HTML",
    ['Alert rate', 'Precision', 'Recall'].every((name) => html.includes(`>${name}</th>`)),
  );
  check('no page text shows a runtime version', !/Node v\d/.test(html));

  // 2. The API answers 429: the page renders, says paused, and is cached for 30 s only.
  mode = '429';
  ({ res, html } = await get('/'));
  check('429: 200 with the page', res.status === 200 && html.includes('Real-time fraud detection'));
  check('429: says live data is paused', html.includes('Live data is paused until 00:00 UTC'));
  check(
    '429: short cache, no stale',
    res.headers.get('cache-control') === DEGRADED,
    res.headers.get('cache-control'),
  );

  // 3. The API doesn't answer within 1.5 s: the page renders with the waking line, quickly.
  mode = 'slow';
  let ms;
  ({ res, html, ms } = await get('/'));
  check(
    'timeout: 200 with the waking line',
    res.status === 200 && html.includes('Waking the demo server'),
  );
  check('timeout: rendered within 2.4 s', ms < 2400, `${ms} ms`);
  check(
    'timeout: short cache, no stale',
    res.headers.get('cache-control') === DEGRADED,
    res.headers.get('cache-control'),
  );

  // 4. The About page gets the normal cache and the headers.
  mode = 'ok';
  ({ res } = await get('/about'));
  check(
    'about: normal cache and CSP',
    res.headers.get('cache-control') === NORMAL && !!res.headers.get('content-security-policy'),
  );

  // 4b. The icons: the tab icon is the shield, not Angular's stock favicon.ico (15,086 bytes,
  // sha256 f9102be8...), and the phone home-screen icon is a PNG the page points to.
  const STOCK_ICO = 'f9102be80297c0529207607be5277b4f90bca89d65988fa1771b91c7894e815f';
  const ico = Buffer.from(
    await (await fetch(`http://localhost:${SSR_PORT}/favicon.ico`)).arrayBuffer(),
  );
  check(
    "icons: favicon.ico is an .ico and isn't Angular's stock file",
    ico.subarray(0, 4).equals(Buffer.from([0, 0, 1, 0])) &&
      createHash('sha256').update(ico).digest('hex') !== STOCK_ICO,
    `${ico.length} bytes`,
  );
  const touch = await fetch(`http://localhost:${SSR_PORT}/apple-touch-icon.png`);
  const png = Buffer.from(await touch.arrayBuffer());
  check(
    'icons: apple-touch-icon.png is served as a PNG',
    touch.status === 200 && png.subarray(1, 4).toString() === 'PNG',
    `${touch.status}, ${png.length} bytes`,
  );
  ({ html } = await get('/about'));
  check(
    'icons: the page links the .ico, the SVG and the phone icon',
    html.includes('href="favicon.ico"') &&
      html.includes('href="favicon.svg"') &&
      html.includes('rel="apple-touch-icon"'),
  );

  // 5. The sample-data view renders the recorded stats on the server, labelled, with no API.
  ({ res, html } = await get('/sample'));
  check(
    'sample: labelled, with recorded stats and the normal cache',
    res.status === 200 &&
      html.includes('Sample data.') &&
      html.includes('>1000<') &&
      res.headers.get('cache-control') === NORMAL,
    res.headers.get('cache-control'),
  );

  // 6. The server render never asked for alerts and never opened a socket (decision A).
  check('server never fetched alerts', hits.alerts === 0, `alerts ${hits.alerts}`);
  check('server never opened a WebSocket', hits.upgrades === 0, `upgrades ${hits.upgrades}`);
} finally {
  ssr.kill();
  api.close();
}

// 7. Production with no FRAUDSVC_API_URL (8c-1, the review's console note): the page says it can't
// connect, offers the sample, and nothing tries localhost, from the server or in the CSP. A
// listener on port 8000, the old fallback, counts any request that still goes there.
const PROD_PORT = SSR_PORT + 2;
let fallbackHits = 0;
const fallbacks = [];
// IPv4 always; IPv6 too where the machine has it, since `localhost` can resolve to either.
for (const host of ['127.0.0.1', '::1']) {
  const server = http.createServer((_req, res) => {
    fallbackHits += 1;
    res.writeHead(503).end();
  });
  server.on('upgrade', (_req, socket) => {
    fallbackHits += 1;
    socket.destroy();
  });
  const ok = await new Promise((resolve) => {
    server.once('error', (error) => resolve(host === '::1' ? false : Promise.reject(error)));
    server.listen(8000, host, () => resolve(true));
  });
  if (ok) fallbacks.push(server);
}
const prodEnv = {
  ...process.env,
  PORT: String(PROD_PORT),
  VERCEL_ENV: 'production',
  VERCEL_URL: 'fraudsvc-dashboard-abc123-team.vercel.app',
  VERCEL_PROJECT_PRODUCTION_URL: 'fraudsvc-dashboard.vercel.app',
};
delete prodEnv.FRAUDSVC_API_URL;
const prod = spawn(process.execPath, ['dist/web/server/server.mjs'], {
  env: prodEnv,
  stdio: ['ignore', 'inherit', 'inherit'],
});
try {
  for (let i = 0; i < 50; i += 1) {
    try {
      await fetch(`http://localhost:${PROD_PORT}/about`);
      break;
    } catch {
      await sleep(200);
    }
  }
  const { res, html } = await get('/', PROD_PORT);
  const csp = res.headers.get('content-security-policy') ?? '';
  check(
    "no API in production: the page says it can't connect and offers the sample",
    res.status === 200 &&
      /This page can(&#39;|')t connect to the demo server right now\./.test(html) &&
      html.includes('href="/sample"'),
  );
  check('no API in production: no Waking up line', !html.includes('Waking the demo server'));
  check(
    'no API in production: the CSP names no localhost',
    !/localhost|127\.0\.0\.1/.test(csp),
    csp,
  );
  check(
    'no API in production: TransferState hands the browser no address',
    html.includes('"fraudsvc.apiUrl":""') && !html.includes('localhost:8000'),
  );
  // Allowed hosts (8c-1): this deployment's own names render; any other vercel.app name gets 400,
  // whether it comes as Host or as the x-forwarded-host Vercel's edge would set.
  const status = (headers) =>
    new Promise((resolve, reject) => {
      http
        .get({ host: '127.0.0.1', port: PROD_PORT, path: '/about', headers }, (r) => {
          r.resume();
          resolve(r.statusCode);
        })
        .on('error', reject);
    });
  const own = await status({ host: 'fraudsvc-dashboard.vercel.app' });
  const deployment = await status({ host: 'fraudsvc-dashboard-abc123-team.vercel.app' });
  const other = await status({ host: 'someone-else.vercel.app' });
  const forwarded = await status({
    host: 'localhost',
    'x-forwarded-host': 'someone-else.vercel.app',
  });
  check(
    "allowed hosts: the production domain and the deployment's URL render",
    own === 200 && deployment === 200,
    `${own}, ${deployment}`,
  );
  check(
    'allowed hosts: another vercel.app host gets 400, as Host or x-forwarded-host',
    other === 400 && forwarded === 400,
    `${other}, ${forwarded}`,
  );
  check(
    'no API in production: nothing reached the old localhost fallback',
    fallbackHits === 0,
    `${fallbackHits}`,
  );
} finally {
  prod.kill();
  fallbacks.forEach((server) => server.close());
}

const passed = results.filter(Boolean).length;
console.log(`\n${passed}/${results.length} checks passed`);
process.exit(passed === results.length ? 0 : 1);

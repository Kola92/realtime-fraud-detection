import {
  AngularNodeAppEngine,
  createNodeRequestHandler,
  isMainModule,
  writeResponseToNodeResponse,
} from '@angular/ssr/node';
import express from 'express';
import { createHash } from 'node:crypto';
import { join } from 'node:path';
import { resolveApiUrl } from './app/services/api-url';

const browserDistFolder = join(import.meta.dirname, '../browser');

const app = express();
// No runtime version in the headers (8b-1 spike review, item 4).
app.disable('x-powered-by');

// Vercel's edge sets these two; Angular then builds https URLs with the real host. Every
// other forwarded header stays untrusted (8b-1 spike review, carried to 8b-4).
const angularApp = new AngularNodeAppEngine({
  trustProxyHeaders: ['x-forwarded-proto', 'x-forwarded-host'],
  allowedHosts: allowedHosts(process.env),
});

/**
 * The hosts this deployment answers on, from Vercel's own variables, added at run time to the
 * build's list (angular.json: localhost only). Angular's list only takes a leading `*.`, which
 * for previews would mean all of `*.vercel.app`; this names this deployment's URL, its branch URL
 * and the production domain instead (8c plan, 8c-1). Any other Host gets a 400. NG_ALLOWED_HOSTS
 * still adds hosts, as it would without this option.
 */
export function allowedHosts(env: Record<string, string | undefined>): string[] {
  const names = ['VERCEL_URL', 'VERCEL_BRANCH_URL', 'VERCEL_PROJECT_PRODUCTION_URL'];
  const extra = (env['NG_ALLOWED_HOSTS'] ?? '').split(',');
  return [...names.map((name) => env[name] ?? ''), ...extra]
    .map((host) => host.trim())
    .filter((host) => host !== '');
}

/** The API's http and ws origins, resolved the same way the app does (api-url.ts). None when
 * there is no API, so production's CSP never names localhost (8c-1). */
export function apiOrigins(apiUrl: string | null): string[] {
  if (apiUrl === null) {
    return [];
  }
  const url = new URL(apiUrl);
  const ws = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return [url.origin, `${ws}//${url.host}`];
}

/**
 * Security headers for a rendered page (8b plan review, change 4). Scripts are limited to the
 * site's own files plus the exact inline scripts this render produced, by hash, so the policy
 * holds on a CDN-cached page as well as a fresh one (a nonce would be cached with the page).
 * Angular's component styles are inline, so styles allow 'unsafe-inline'.
 */
export function securityHeaders(html: string, apiUrl: string | null): Record<string, string> {
  const hashes = new Set<string>();
  for (const match of html.matchAll(/<script(?<attrs>[^>]*)>(?<body>[\s\S]*?)<\/script>/g)) {
    const { attrs = '', body = '' } = match.groups ?? {};
    if (/\ssrc=/.test(attrs) || /type="application\/json"/.test(attrs)) {
      continue;
    }
    hashes.add(`'sha256-${createHash('sha256').update(body).digest('base64')}'`);
  }
  const csp = [
    "default-src 'self'",
    `script-src 'self' ${[...hashes].join(' ')}`.trim(),
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    ['connect-src', "'self'", ...apiOrigins(apiUrl)].join(' '),
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "object-src 'none'",
  ].join('; ');
  return {
    'Content-Security-Policy': csp,
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
  };
}

/**
 * Serve static files from /browser (locally; on Vercel the CDN serves them).
 */
app.use(
  express.static(browserDistFolder, {
    maxAge: '1y',
    index: false,
    redirect: false,
  }),
);

/**
 * Render every other request with Angular, then add the security headers.
 */
app.use((req, res, next) => {
  angularApp
    .handle(req)
    .then(async (response) => {
      if (!response) {
        return next();
      }
      if (!(response.headers.get('Content-Type') ?? '').startsWith('text/html')) {
        return writeResponseToNodeResponse(response, res);
      }
      const html = await response.text();
      const headers = new Headers(response.headers);
      for (const [name, value] of Object.entries(
        securityHeaders(html, resolveApiUrl(process.env)),
      )) {
        headers.set(name, value);
      }
      return writeResponseToNodeResponse(
        new Response(html, { status: response.status, statusText: response.statusText, headers }),
        res,
      );
    })
    .catch(next);
});

/**
 * Start the server if this module is the main entry point, or it is ran via PM2.
 * The server listens on the port defined by the `PORT` environment variable, or defaults to 4000.
 */
if (isMainModule(import.meta.url) || process.env['pm_id']) {
  const port = process.env['PORT'] || 4000;
  app.listen(port, (error) => {
    if (error) {
      throw error;
    }

    console.log(`Node Express server listening on http://localhost:${port}`);
  });
}

/**
 * Request handler used by the Angular CLI (for dev-server and during build) or Firebase Cloud Functions.
 */
export const reqHandler = createNodeRequestHandler(app);

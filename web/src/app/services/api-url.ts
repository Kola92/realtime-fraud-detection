/** The local API that `ng serve` and the tests talk to. */
export const DEFAULT_API_URL = 'http://localhost:8000';

type Env = Record<string, string | undefined> | undefined;

/**
 * The API's address from the server's environment, or `null` for "no API".
 *
 * Production never falls back to localhost: on Vercel production with no FRAUDSVC_API_URL the
 * page says it can't connect and makes no request (8c plan, 8c-1; the review's console note). In
 * development and on previews the localhost default stays, so a local API still works.
 */
export function resolveApiUrl(env: Env): string | null {
  const set = env?.['FRAUDSVC_API_URL']?.trim();
  if (set) {
    return set.endsWith('/') ? set.slice(0, -1) : set;
  }
  return env?.['VERCEL_ENV'] === 'production' ? null : DEFAULT_API_URL;
}

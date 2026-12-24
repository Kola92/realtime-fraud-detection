/**
 * How long Vercel's CDN may keep a server-rendered page (step 8b plan, section 2.2).
 * - A normal page: 5 minutes, served stale for 10 more while a fresh one renders.
 * - A degraded page, rendered when the server's fetch timed out or got a 429 or 5xx: 30 s
 *   and never stale, so a "waking" or "paused until 00:00 UTC" page isn't served to everyone
 *   for 15 minutes, or past midnight (8b plan review, change 2).
 */
export const PAGE_CACHE_CONTROL = 'public, s-maxage=300, stale-while-revalidate=600';
export const DEGRADED_CACHE_CONTROL = 'public, s-maxage=30';

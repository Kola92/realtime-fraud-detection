import { RenderMode, ServerRoute } from '@angular/ssr';
import { PAGE_CACHE_CONTROL } from './cache-policy';

// Every route renders per request on the server (ADR-015 D4). The dashboard lowers its own
// cache time when its server fetch failed (cache-policy.ts).
export const serverRoutes: ServerRoute[] = [
  { path: '**', renderMode: RenderMode.Server, headers: { 'Cache-Control': PAGE_CACHE_CONTROL } },
];

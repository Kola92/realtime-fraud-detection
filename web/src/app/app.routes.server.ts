import { RenderMode, ServerRoute } from '@angular/ssr';

// The spike proves rendering on the server, so every route renders per request (ADR-015 D4).
export const serverRoutes: ServerRoute[] = [{ path: '**', renderMode: RenderMode.Server }];

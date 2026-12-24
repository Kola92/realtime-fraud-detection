# Dashboard (Angular 22 with SSR)

The live dashboard for the fraud detection demo. Step 8b of the build plan; the spike (commit
8b-1) proves that `@angular/ssr` renders on Vercel's free tier.

```bash
cd web
npm ci
npm run build                          # browser and server bundles in dist/web
node dist/web/server/server.mjs        # SSR on http://localhost:4000
npx ng test --watch=false              # unit tests (Vitest)
```

On Vercel, the project's Root Directory is `web`. `vercel.json` serves static files from
`dist/web/browser` through the CDN and rewrites every page route to `api/index.mjs`, which calls
the Angular server's request handler. Rendered pages carry
`Cache-Control: public, s-maxage=300, stale-while-revalidate=600`.

// Vercel's Node function for every page route (step 8b plan, section 2.5). Static files are
// served from dist/web/browser by Vercel's CDN and never reach this function.
export default async function handler(req, res) {
  const { reqHandler } = await import('../dist/web/server/server.mjs');
  return reqHandler(req, res);
}

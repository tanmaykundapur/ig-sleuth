// @ts-check
import { defineConfig } from 'astro/config';

import react from '@astrojs/react';

import tailwindcss from '@tailwindcss/vite';

import sitemap from '@astrojs/sitemap';

// Tier-1 SEO foundation. `site` powers canonical + OG links (read
// from Astro.site in BaseLayout.astro). The /stats JSON endpoint is
// intentionally excluded from the sitemap — it's not a public page.
//
// Site URL: in production this MUST come from PUBLIC_SITE_URL env
// var. The localhost fallback is intentionally NOT a real-looking
// domain so a careless deploy without an env var fails loudly
// (sitemap + canonical URLs would point to localhost) rather than
// silently seeding a placeholder URL into search-engine indexes.
const isProd = process.env.NODE_ENV === 'production';
if (isProd && !process.env.PUBLIC_SITE_URL) {
  throw new Error(
    'PUBLIC_SITE_URL must be set for production builds. ' +
    'Without it, canonical URLs + OG URLs + sitemap would all ' +
    'point to localhost, which Google would happily index.'
  );
}
const site = process.env.PUBLIC_SITE_URL ?? 'http://localhost:4321';

export default defineConfig({
  site,

  integrations: [
    react(),
    sitemap({
      // /stats is the Json endpoint serving the landing-page counter.
      // No UI links to it, so don't index it.
      filter: (page) => !page.includes('/stats'),
    }),
  ],

  vite: {
    plugins: [tailwindcss()]
  }
});

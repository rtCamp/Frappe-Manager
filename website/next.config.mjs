import { createMDX } from 'fumadocs-mdx/next';

const withMDX = createMDX();

// Deploy target is https://opensource.rtcamp.com/Frappe-Manager/, so the
// default here matches that path. The deploy workflow overrides this for the
// interim `next/` preview subdirectory on the same Pages branch (and for a
// fork's own `owner.github.io/repo` path), since basePath is baked in at
// build time and the site does not live at the final path until cutover.
const basePath = process.env.NEXT_BASE_PATH ?? '/Frappe-Manager';

// Drives `metadataBase` (see app/layout.tsx), which turns the relative
// `og:image` paths fumadocs/lib/shared.ts builds into absolute ones. Same
// fork-override convention as NEXT_PUBLIC_GITHUB_USER/REPO below: the real
// deploy target is the default, a fork's workflow run can set its own.
const siteUrl = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://opensource.rtcamp.com';

/** @type {import('next').NextConfig} */
const config = {
  output: 'export',
  reactStrictMode: true,
  basePath,
  // The current zensical/mkdocs site uses directory URLs (`./changelog/`,
  // not `./changelog.html`); matching that here keeps inbound/outbound links
  // between the two sites working the same way.
  trailingSlash: true,
  images: {
    unoptimized: true,
  },
  // Dev-only: the Next devtools button docks bottom-left, exactly over the
  // sidebar's theme toggle at common widths, and eats its clicks. Static
  // exports never render it, so this moves it only where it exists.
  devIndicators: {
    position: 'top-right',
  },
  // Dev-only: lets a cloudflared quick tunnel serve the dev server with
  // working hydration; Next otherwise rejects dev-asset and action requests
  // from an origin it does not know, and interactivity dies silently there.
  allowedDevOrigins: ['*.trycloudflare.com'],
  env: {
    // fumadocs-core's client search helper (components/search.tsx) and the
    // OG-image URL builder (lib/shared.ts) both need the basePath at runtime
    // in the browser. Next only applies basePath itself to assets it
    // renders via next/link or next/image, not to plain strings our own
    // code builds, so neither would otherwise know it's missing one.
    NEXT_PUBLIC_BASE_PATH: basePath,
    NEXT_PUBLIC_SITE_URL: siteUrl,
  },
};

export default withMDX(config);

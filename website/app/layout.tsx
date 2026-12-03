import { Inter } from 'next/font/google';
import type { Metadata } from 'next';
import { Provider } from '@/components/provider';
import { DocsLayout } from 'fumadocs-ui/layouts/docs';
import { baseOptions } from '@/lib/layout.shared';
import { source } from '@/lib/source';
import './global.css';
// theme-lab:start
import LabPanel from '@/app/variants/lab-panel';
// theme-lab:end

const inter = Inter({
  subsets: ['latin'],
});

// Lets `og:image` (lib/shared.ts' getPageImageUrl) and other relative
// metadata URLs resolve against the real deployed origin instead of Next's
// `http://localhost:3000` dev fallback. Same fork-override convention as
// gitConfig: NEXT_PUBLIC_SITE_URL is baked in by next.config.mjs,
// overridable per-build so a fork's own Pages domain gets used instead of
// hardcoding the upstream one.
export const metadata: Metadata = {
  metadataBase: new URL(process.env.NEXT_PUBLIC_SITE_URL!),
};

// TEMPORARY — theme lab pre-paint restore. Reads the picks the operator made
// at /variants/ (same storage key as app/variants/page.tsx) and sets the
// data-v-<element> attributes on <html> before first paint, so navigation
// and reload don't flash the default variant. The `<script>` below is
// stripped out of production builds by scripts/build.mjs, alongside the
// `@import` in global.css and the whole app/variants/ directory — see that
// script for how `bun run build` guarantees none of it reaches website/out.
// Delete this constant (and the `<script>` tag using it) once the picks are
// baked into app/global.css as plain rules and app/variants/ is removed.
const THEME_LAB_RESTORE = `(function(){try{var p=JSON.parse(localStorage.getItem('fm-theme-lab-picks')||'{}');var h=document.documentElement;for(var k in p){if(p[k])h.setAttribute('data-v-'+k,p[k]);}}catch(e){}})();`;

export default function Layout({ children }: LayoutProps<'/'>) {
  return (
    <html lang="en" className={inter.className} suppressHydrationWarning>
      <body className="flex flex-col min-h-screen">
        {/* theme-lab:start */}
        <script dangerouslySetInnerHTML={{ __html: THEME_LAB_RESTORE }} />
        <LabPanel />
        {/* theme-lab:end */}
        <Provider>
          <DocsLayout tree={source.getPageTree()} {...baseOptions()}>
            {children}
          </DocsLayout>
        </Provider>
      </body>
    </html>
  );
}

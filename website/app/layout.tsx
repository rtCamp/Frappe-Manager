import { Inter } from 'next/font/google';
import type { Metadata } from 'next';
import { Provider } from '@/components/provider';
import { DocsLayout } from 'fumadocs-ui/layouts/docs';
import { baseOptions } from '@/lib/layout.shared';
import { source } from '@/lib/source';
import './global.css';
import LabPanel from '@/app/variants/lab-panel';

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

// Theme lab pre-paint restore: reads the picks whoever found the lab made and
// sets the data-v-<element> attributes on <html> before first paint, so
// navigation and reload don't flash the default variant. A reader who never
// unlocked it has nothing in that storage key, so this does nothing for them.
const THEME_LAB_RESTORE = `(function(){try{var p=JSON.parse(localStorage.getItem('fm-theme-lab-picks')||'{}');var h=document.documentElement;for(var k in p){if(p[k])h.setAttribute('data-v-'+k,p[k]);}}catch(e){}})();`;

export default function Layout({ children }: LayoutProps<'/'>) {
  return (
    // data-palette is the single palette switch: the orange set survives in
    // global.css under html[data-palette="orange"] — flip the value here to restore it.
    <html lang="en" data-palette="rtcamp" className={inter.className} suppressHydrationWarning>
      <body className="flex flex-col min-h-screen">
        <script dangerouslySetInnerHTML={{ __html: THEME_LAB_RESTORE }} />
        <LabPanel />
        <Provider>
          <DocsLayout tree={source.getPageTree()} {...baseOptions()}>
            {children}
          </DocsLayout>
        </Provider>
      </body>
    </html>
  );
}

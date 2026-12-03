import { Inter } from 'next/font/google';
import type { Metadata } from 'next';
import { Provider } from '@/components/provider';
import { DocsLayout } from 'fumadocs-ui/layouts/docs';
import { baseOptions } from '@/lib/layout.shared';
import { source } from '@/lib/source';
import './global.css';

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

export default function Layout({ children }: LayoutProps<'/'>) {
  return (
    <html lang="en" className={inter.className} suppressHydrationWarning>
      <body className="flex flex-col min-h-screen">
        <Provider>
          <DocsLayout tree={source.getPageTree()} {...baseOptions()}>
            {children}
          </DocsLayout>
        </Provider>
      </body>
    </html>
  );
}

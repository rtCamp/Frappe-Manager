'use client';

import { useEffect, useId, useRef, useState } from 'react';

/**
 * Renders a mermaid diagram from raw chart source.
 *
 * `chart` is passed to `mermaid.render()` untouched, so a leading
 * `%%{init: {...}}%%` directive in the source is honoured by mermaid itself:
 * nothing here parses or strips it.
 */
export function Mermaid({ chart }: { chart: string }) {
  const id = useId().replace(/[:]/g, '-');
  const containerRef = useRef<HTMLDivElement>(null);
  const [svg, setSvg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    async function render() {
      // Dynamic import on purpose: `mermaid` touches `document`/DOM APIs at
      // module init, which crashes `next build`'s server-side render pass of
      // this client component (used during static export prerendering). A
      // static top-level import would run on the server; this effect only
      // ever runs in the browser.
      const { default: mermaid } = await import('mermaid');
      mermaid.initialize({
        startOnLoad: false,
        securityLevel: 'loose',
        fontFamily: 'inherit',
        theme: document.documentElement.classList.contains('dark') ? 'dark' : 'default',
      });

      try {
        const { svg } = await mermaid.render(`mermaid-${id}`, chart);
        if (!cancelled) {
          setSvg(svg);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      }
    }

    void render();

    return () => {
      cancelled = true;
    };
  }, [chart, id]);

  if (error) {
    return (
      <pre className="overflow-auto rounded-lg border border-red-500/50 bg-fd-secondary/50 p-4 text-sm text-red-500">
        Mermaid render error: {error}
      </pre>
    );
  }

  return (
    <div
      ref={containerRef}
      className="not-prose my-4 flex justify-center overflow-auto rounded-lg border bg-fd-card p-4 [&_svg]:max-w-full"
      // eslint-disable-next-line react/no-danger
      dangerouslySetInnerHTML={svg ? { __html: svg } : undefined}
    >
      {svg ? undefined : <span className="text-fd-muted-foreground text-sm">Rendering diagram…</span>}
    </div>
  );
}

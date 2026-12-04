'use client';

import { useEffect, useId, useRef, useState } from 'react';

/**
 * Renders a mermaid diagram from raw chart source.
 *
 * `chart` is passed to `mermaid.render()` untouched, so a leading
 * `%%{init: {...}}%%` directive in the source is honoured by mermaid itself:
 * nothing here parses or strips it.
 *
 * Mermaid only ever runs client-side (see the dynamic import below), so the
 * server-rendered HTML -- what a no-JS reader, a search indexer, or the
 * site's "Copy Markdown" extractor actually sees -- would otherwise contain
 * no trace of the diagram. Until the client effect produces a real `svg`,
 * this renders the chart source itself (init directive stripped, since
 * that's mermaid config noise, not diagram content) as plain text, so
 * content exists even where the effect never runs.
 */
function stripInitDirective(chart: string) {
  return chart.replace(/^%%\{[\s\S]*?\}%%\s*\n?/, '');
}

export function Mermaid({ chart }: { chart: string }) {
  const id = useId().replace(/[:]/g, '-');
  const containerRef = useRef<HTMLDivElement>(null);
  const [svg, setSvg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Bumped when the theme or the lab's typeface pick changes: mermaid measures
  // every label at render time, so a font swapped in afterwards leaves boxes
  // sized for the old one and the text spills out of them.
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const observer = new MutationObserver(() => setRevision((n) => n + 1));
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['class', 'data-v-font'],
    });
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    let cancelled = false;

    async function render() {
      // Dynamic import on purpose: `mermaid` touches `document`/DOM APIs at
      // module init, which crashes `next build`'s server-side render pass of
      // this client component (used during static export prerendering). A
      // static top-level import would run on the server; this effect only
      // ever runs in the browser.
      const { default: mermaid } = await import('mermaid');
      // Mermaid measures labels with whatever font is loaded AT RENDER TIME,
      // then the SVG is painted in the webfont that arrives later -- on a cold
      // load the boxes are sized for the fallback and the text overruns them.
      await document.fonts.ready;
      const styles = getComputedStyle(document.body);
      const token = (name: string) => styles.getPropertyValue(name).trim();
      mermaid.initialize({
        startOnLoad: false,
        securityLevel: 'loose',
        // A real stack, never `inherit`: mermaid measures every label by
        // laying it out in a detached node with THIS family, and `inherit`
        // resolves there to the browser default, so every box and edge label
        // is sized for a font the diagram is not drawn in and the text is cut
        // off. The site font is read off <body> so the two always agree.
        fontFamily: styles.fontFamily,
        theme: 'base',
        // Root-level, not only under `flowchart`: mermaid 11+ reads the root
        // flag in the renderers that draw node labels, so the nested one alone
        // leaves them as foreignObject HTML (measured in a detached div, drawn
        // in the page's font, hence clipped).
        htmlLabels: false,
        // SVG <text>, not foreignObject HTML: mermaid sizes an HTML label by
        // measuring it in a detached div, which is laid out before the page's
        // font is applied, so every box came out narrower than the text drawn
        // into it and the labels were clipped. SVG labels are measured with
        // the same text metrics that draw them.
        flowchart: { htmlLabels: false, useMaxWidth: true, padding: 12 },
        sequence: { useMaxWidth: true },
        themeVariables: {
          fontSize: '14px',
          background: token('--color-fd-card'),
          primaryColor: token('--color-fd-muted'),
          primaryTextColor: token('--color-fd-foreground'),
          primaryBorderColor: token('--color-fd-border'),
          secondaryColor: token('--color-fd-accent'),
          tertiaryColor: token('--color-fd-card'),
          lineColor: token('--color-fd-muted-foreground'),
          textColor: token('--color-fd-foreground'),
          mainBkg: token('--color-fd-muted'),
          nodeBorder: token('--color-fd-border'),
          // A subgraph is a boundary, not an object: its border is load-bearing
          // (it is what separates the shared tier from one bench), but a fill or a
          // shadow makes it read as a panel sitting on the page. Same for edge
          // labels, where a filled chip behind the text reads as another node.
          clusterBkg: 'transparent',
          clusterBorder: token('--color-fd-border'),
          edgeLabelBackground: token('--color-fd-background'),
          titleColor: token('--color-fd-foreground'),
        },
      });

      try {
        const { svg } = await mermaid.render(`mermaid-${id}`, chart);
        if (!cancelled) {
          // Mermaid's base theme hard-codes `filter: drop-shadow(rgb(185,185,185) 1px 2px 2px)`
          // on every cluster, inside the svg's own <style> scoped by element id, so no theme
          // variable and no outside rule can reach it. It paints a subgraph as a raised panel
          // in light mode and a grey halo in dark.
          setSvg(svg.replace(/filter:\s*drop-shadow\([^)]*\)\s*;?/g, ''));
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
  }, [chart, id, revision]);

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
      // Mermaid writes the family it MEASURED with into the svg's own <style>, so
      // the drawn text must keep inheriting from there, never from the page: a
      // lab typeface cascading in would re-size text inside boxes already laid
      // out. `w-full h-auto` scales the finished drawing to the column instead
      // of scrolling it.
      className="not-prose my-6 overflow-hidden [&_svg]:h-auto [&_svg]:w-full"
      // eslint-disable-next-line react/no-danger
      dangerouslySetInnerHTML={svg ? { __html: svg } : undefined}
    >
      {svg ? undefined : (
        <pre className="text-fd-muted-foreground overflow-auto text-xs">
          <code>{stripInitDirective(chart)}</code>
        </pre>
      )}
    </div>
  );
}

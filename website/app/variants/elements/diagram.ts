// Theme lab elements — what a mermaid diagram looks like INSIDE the frame
// (elements/chrome.ts owns the frame itself). See elements/text.ts for the
// shared rules.
//
// Mermaid renders client-side with `htmlLabels: false` and reads its
// `themeVariables` from the site's `--color-fd-*` tokens at render time
// (components/mermaid.tsx), so none of that is reachable from here — these
// rules are plain CSS painted over the rendered SVG afterwards. Every
// fill/stroke mermaid sets is a presentation attribute (or, for the two
// spots noted below, an inline `style`), so a same-or-higher-specificity CSS
// rule always wins; confirmed against the live DOM at /deploy/pipeline/ and
// /reference/architecture/, not guessed from mermaid's source.
//
// Shape anatomy actually in the DOM (mermaid 11's "neo" renderer):
//   - a plain-rectangle node is `rect.basic.label-container` directly;
//     a stadium/rounded node is `g.basic.label-container.outer-path > path`
//     with no class of its own, so `.node .basic` (not `.node rect`) is the
//     one selector that reaches both — CSS fill/stroke inherit from the `g`
//     down to its `path` child exactly like they would in plain SVG.
//   - node/edge/cluster label text is `text > tspan.text-outer-tspan >
//     tspan.text-inner-tspan`; the OUTER tspan carries no attributes of its
//     own (font-size inherits to it fine from `text`), but the INNER one
//     carries `font-weight="normal"` directly, so a weight override has to
//     target `.text-inner-tspan` itself or it's a no-op (verified live).
//   - the connector path's `stroke-dasharray`/`stroke-dashoffset` and the
//     arrowhead glyph's `stroke-width`/`stroke-dasharray` are set as inline
//     `style`, not attributes, so only those two spots need `!important`.
import type { ElementConfig } from '../config';

export const DIAGRAM_ELEMENTS: ElementConfig[] = [
  {
    key: 'diagram',
    label: 'Mermaid diagram internals',
    why: '8 diagrams on 5 pages carry their own nodes, connectors and labels — the mermaid element only covers the card around them.',
    previewId: 'mermaid',
    variants: [
      {
        id: 'a',
        label: 'Card nodes, hairline border, solid lines (today)',
      },
      {
        id: 'b',
        label: 'Tinted nodes, borderless, soft lines',
        note: 'Accent wash in place of the border; connectors drop to the muted colour so the boxes carry the structure.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: color-mix(in srgb, var(--color-fd-primary) 10%, var(--color-fd-card)) !important;',
              'stroke: none !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-muted-foreground) !important;',
              'stroke-width: 1px !important;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Outline only, accent border, accent arrows',
        note: 'No fill anywhere: the node is a hole in the page, and the arrowheads pick up the same accent line.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: transparent !important;',
              'stroke: var(--color-fd-primary) !important;',
              'stroke-width: 2px !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-primary) !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] marker path, #nd-page svg[id^='mermaid-'] marker polygon",
            css: [
              'fill: var(--color-fd-primary) !important;',
              'stroke: var(--color-fd-primary) !important;',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Schematic: square, heavy, black on white',
        note: 'Square corners, 2.5px foreground borders and matching connectors -- an engineering drawing rather than a set of cards.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: var(--color-fd-background) !important;',
              'stroke: var(--color-fd-foreground) !important;',
              'stroke-width: 2.5px !important;',
              'rx: 0 !important;',
              'ry: 0 !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-foreground) !important;',
              'stroke-width: 1.5px !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] marker path, #nd-page svg[id^='mermaid-'] marker polygon",
            css: [
              'fill: var(--color-fd-foreground) !important;',
              'stroke: var(--color-fd-foreground) !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .text-inner-tspan",
            css: [
              'font-weight: 600 !important;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Elevated cards, no stroke, pale lines',
        note: 'Nodes lift off the surface on a real shadow and the connectors recede, so the eye follows the boxes first.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: var(--color-fd-background) !important;',
              'stroke: none !important;',
              'rx: 10px !important;',
              'ry: 10px !important;',
              'filter: drop-shadow(0 2px 6px rgb(0 0 0 / 0.18)) !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-border) !important;',
              'stroke-width: 1.5px !important;',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Accent flow: thick coloured connectors',
        note: 'The lines, not the boxes, carry the accent: triple-weight accent connectors with oversized arrowheads against quiet nodes.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-primary) !important;',
              'stroke-width: 3px !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] marker path, #nd-page svg[id^='mermaid-'] marker polygon",
            css: [
              'fill: var(--color-fd-primary) !important;',
              'stroke: var(--color-fd-primary) !important;',
              'transform: scale(1.6) !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: var(--color-fd-card) !important;',
              'stroke: var(--color-fd-border) !important;',
              'filter: none !important;',
            ],
          },
        ],
      },
      {
        id: 'g',
        label: 'Sketch: everything dashed and muted',
        note: 'Dashed connectors AND dashed node borders. The labels keep their halo, since text sitting straight on a dashed line is unreadable.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-muted-foreground) !important;',
              'stroke-dasharray: 8px 6px !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: transparent !important;',
              'stroke: var(--color-fd-muted-foreground) !important;',
              'stroke-dasharray: 5px 4px !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel .background",
            css: [
              'fill: var(--color-fd-card) !important;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Inverted: dark nodes, light labels',
        note: 'Nodes become solid foreground blocks with reversed text, which separates them from the page surface without any border at all.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: var(--color-fd-foreground) !important;',
              'stroke: none !important;',
              'rx: 6px !important;',
              'ry: 6px !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .text-inner-tspan, #nd-page svg[id^='mermaid-'] .node text",
            css: [
              'fill: var(--color-fd-background) !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-foreground) !important;',
            ],
          },
        ],
      },
      {
        id: 'i',
        label: 'Monochrome blueprint',
        note: 'A fixed navy field with pale ink, independent of the page theme -- the diagram reads as a plate dropped into the page.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-']",
            css: [
              'background: #0b2545;',
              'border-radius: 8px;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: #0b2545 !important;',
              'stroke: #cfe3ff !important;',
              'stroke-width: 1.25px !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .text-inner-tspan, #nd-page svg[id^='mermaid-'] .node text, #nd-page svg[id^='mermaid-'] .edgeLabel text",
            css: [
              'fill: #cfe3ff !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel text",
            css: [
              'stroke: #0b2545 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel .background",
            css: [
              'fill: #0b2545 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: #7ea8e0 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] marker path, #nd-page svg[id^='mermaid-'] marker polygon",
            css: [
              'fill: #7ea8e0 !important;',
              'stroke: #7ea8e0 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .cluster rect",
            css: [
              'fill: #0e2f5a !important;',
              'stroke: #7ea8e0 !important;',
            ],
          },
        ],
      },
      {
        id: 'j',
        label: 'Tinted clusters, chipped edge labels',
        note: 'For the diagrams that have subgraphs: the panel takes an accent tint and dashed border, and every edge label becomes a bordered chip.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .cluster rect",
            css: [
              'fill: color-mix(in srgb, var(--color-fd-primary) 8%, transparent) !important;',
              'stroke: var(--color-fd-primary) !important;',
              'stroke-dasharray: 6px 4px !important;',
              'rx: 8px !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .cluster-label .text-inner-tspan, #nd-page svg[id^='mermaid-'] .cluster text",
            css: [
              'font-weight: 700 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel .background",
            css: [
              'fill: var(--color-fd-background) !important;',
              'stroke: var(--color-fd-border) !important;',
              'rx: 4px !important;',
              'opacity: 1 !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel text",
            css: [
              'stroke-width: 0 !important;',
            ],
          },
        ],
      },
      {
        id: 'k',
        label: 'Tinted nodes, dashed connectors',
        note: 'The borderless tint of b, but the links read as dashed paths, which separates the boxes from the flow between them.',
        rules: [
          {
            selector: "#nd-page svg[id^='mermaid-'] .node .label-container, #nd-page svg[id^='mermaid-'] .node .label-container path",
            css: [
              'fill: color-mix(in srgb, var(--color-fd-primary) 10%, var(--color-fd-card)) !important;',
              'stroke: none !important;',
              'filter: none !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgePaths path",
            css: [
              'stroke: var(--color-fd-muted-foreground) !important;',
              'stroke-dasharray: 7px 5px !important;',
            ],
          },
          {
            selector: "#nd-page svg[id^='mermaid-'] .edgeLabel .background",
            css: [
              'fill: var(--color-fd-card) !important;',
            ],
          },
        ],
      },
    ],
  },
];

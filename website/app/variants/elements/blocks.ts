// Theme lab elements — blocks. One module per owner group so several editors
// can work at once without colliding in a single file; config.ts assembles
// them into ELEMENTS in the order the picker shows.
//
// Variant `a` is always today's look and carries no `rules`. Ids are letters
// from VARIANT_IDS in order, with no gaps, and NEVER renumbered: picks are
// stored against them.
import type { ElementConfig } from '../config';

export const BLOCKS_ELEMENTS: ElementConfig[] = [
  {
    key: 'callout',
    label: 'Callouts',
    why: '118 callouts on 27 pages — info 49, warn 43, idea 20, error 6; ~19 titles carry inline code.',
    previewId: 'callout',
    variants: [
      { id: 'a', label: 'Bare left rule, no fill (today)' },
      {
        id: 'b',
        label: 'Filled card, visible icon',
        note: 'Thin coloured accent bar instead of the default left rule.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: var(--color-fd-card);',
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 10px;',
              'padding: 0.85rem 1rem;',
              'gap: 0.6rem;',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['width: 3px;', 'opacity: 1;', 'border-radius: 2px;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > svg",
            css: ['display: block;'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Outline only',
        note: 'No fill, a coloured border instead of a bar.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: none;',
              'border: 1px solid color-mix(in srgb, var(--callout-color) 55%, var(--color-fd-border));',
              'border-radius: 10px;',
              'padding: 0.85rem 1rem;',
              'gap: 0.6rem;',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['display: none;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > svg",
            css: ['display: block;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Strong per-kind fill + chip',
        note: 'Tinted fill, coloured border and a solid chip in place of the thin bar/icon — distinguishes the four real kinds (info/warn/idea/error) at a glance.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: color-mix(in srgb, var(--callout-color) 12%, var(--color-fd-background));',
              'border: 1px solid color-mix(in srgb, var(--callout-color) 50%, transparent);',
              'border-radius: 10px;',
              'padding: 0.85rem 1rem;',
              'gap: 0.65rem;',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: [
              'width: 22px;',
              'height: 22px;',
              'flex: none;',
              'align-self: flex-start;',
              'opacity: 1;',
              'border-radius: 6px;',
              'background: color-mix(in srgb, var(--callout-color) 70%, var(--color-fd-background));',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > svg",
            css: ['display: none;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Wide solid rail, square corners',
        note: 'The accent rail triples in width and the card drops its rounding entirely — a rail-first read instead of a card-first one.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: ['background: none;', 'border: none;', 'border-radius: 0;', 'padding: 0.75rem 1rem;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['width: 8px;', 'opacity: 1;', 'border-radius: 0;'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Sharp corners, light tint',
        note: 'A faint per-kind tint with no border and no rounding — quieter than "d", geometric instead of soft.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: color-mix(in srgb, var(--callout-color) 8%, var(--color-fd-background));',
              'border: none;',
              'border-radius: 0;',
              'padding: 0.85rem 1rem;',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['border-radius: 0;'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Bold caps title, plain body',
        note: 'The title (not the card) carries the emphasis: small, bold, letter-spaced caps in the kind\'s colour; the card itself stays bare.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color'] > div:last-child > p",
            css: [
              'text-transform: uppercase;',
              'font-size: 0.75rem;',
              'font-weight: 700;',
              'letter-spacing: 0.05em;',
              'color: var(--callout-color);',
              'margin-bottom: 0.3rem;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Quiet aside, icon hidden',
        note: 'No fill, no border, no icon — a thin tinted rule and muted text are the only cues, for callouts that shouldn\'t compete with the body.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: none;',
              'border: none;',
              'padding: 0.4rem 0 0.4rem 0.9rem;',
              'font-size: 0.875em;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['width: 2px;', 'opacity: 1;', 'background: color-mix(in srgb, var(--callout-color) 45%, transparent) !important;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > svg",
            css: ['display: none;'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Loud banner, top bar, bigger icon',
        note: 'Full-width strong tint and a thick top (not left) bar read as a banner, not an inline note; the icon scales up to match.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: [
              'background: color-mix(in srgb, var(--callout-color) 18%, var(--color-fd-background));',
              'border: none;',
              'border-top: 4px solid var(--callout-color);',
              'border-radius: 6px;',
              'padding: 1.1rem 1.25rem;',
            ],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['display: none;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > svg",
            css: ['width: 1.5rem;', 'height: 1.5rem;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div:last-child > p",
            css: ['font-size: 1.05em;', 'font-weight: 700;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Compact, dense padding, small type',
        note: 'For pages that stack several callouts back to back: smaller padding, gap and type throughout.',
        rules: [
          {
            selector: "#nd-page div[style*='--callout-color']",
            css: ['padding: 0.5rem 0.65rem;', 'gap: 0.45rem;', 'font-size: 0.8125rem;', 'border-radius: 6px;'],
          },
          {
            selector: "#nd-page div[style*='--callout-color'] > div[role='none']",
            css: ['width: 2px;'],
          },
        ],
      },
    ],
  },
  {
    key: 'table',
    label: 'Tables',
    why: '92 tables on 40 pages; 9 cells run past 40 words, so the long-cell variant is load-bearing, not an edge case.',
    previewId: 'table',
    variants: [
      { id: 'a', label: 'Hairline rows (today)' },
      {
        id: 'b',
        label: 'Zebra striping',
        note: 'No per-row borders, even horizontal padding.',
        rules: [
          {
            selector: '.prose table',
            css: ['border-collapse: separate;', 'border-spacing: 0;'],
          },
          {
            selector: '.prose thead tr,\n.prose tbody tr:nth-child(even)',
            css: ['background: var(--color-fd-muted);'],
          },
          { selector: '.prose tbody tr', css: ['border-bottom: none;'] },
          {
            selector: '.prose th,\n.prose td',
            css: ['border: none;', 'padding: 0.5rem 0.75rem;'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Strong header, full grid',
        note: 'Full hairline grid, both vertical and horizontal.',
        rules: [
          {
            selector: '.prose table',
            css: ['border: 1px solid var(--color-fd-border);', 'border-collapse: collapse;'],
          },
          {
            selector: '.prose th,\n.prose td',
            css: ['border: 1px solid var(--color-fd-border);', 'padding: 0.45rem 0.75rem;'],
          },
          {
            selector: '.prose thead th',
            css: [
              'background: var(--color-fd-muted);',
              'font-weight: 700;',
              'text-transform: uppercase;',
              'font-size: 0.75rem;',
              'letter-spacing: 0.04em;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Built for a long cell',
        note: 'The label column shrinks to its content (auto layout, not fixed); the rest absorbs the remaining width and wraps with roomy line-height instead of the typography plugin\'s tight default — load-bearing for the 9 cells over 40 words.',
        rules: [
          { selector: '.prose table', css: ['width: 100%;'] },
          {
            selector: '.prose td,\n.prose th',
            css: [
              'vertical-align: top;',
              'line-height: 1.55;',
              'padding-top: 0.6rem;',
              'padding-bottom: 0.6rem;',
              'overflow-wrap: anywhere;',
            ],
          },
          {
            selector: '.prose th:first-child,\n.prose td:first-child',
            css: ['width: 1%;', 'white-space: nowrap;', 'padding-inline-end: 1.25rem;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Solid header fill, accent rule',
        note: 'The header gets a strong accent-tinted background instead of flat grey; rows stay plain with no vertical grid lines.',
        rules: [
          { selector: '.prose table', css: ['border-collapse: collapse;'] },
          {
            selector: '.prose thead th',
            css: [
              'background: color-mix(in srgb, var(--color-fd-primary) 16%, var(--color-fd-background));',
              'border-bottom: 2px solid var(--color-fd-primary);',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Header rule only, borderless body',
        note: 'No header fill and no per-row hairlines — just one bold rule under the header row.',
        rules: [
          {
            selector: '.prose thead th',
            css: ['background: none;', 'border-bottom: 2px solid var(--color-fd-foreground);', 'font-weight: 600;'],
          },
          { selector: '.prose tbody tr', css: ['border-bottom: none;'] },
        ],
      },
      {
        id: 'g',
        label: 'Compact padding, smaller type',
        note: 'For long reference tables: tighter rows so more fit on screen.',
        rules: [
          { selector: '.prose th,\n.prose td', css: ['padding: 0.25rem 0.5rem;', 'font-size: 0.8125rem;'] },
        ],
      },
      {
        id: 'h',
        label: 'Roomy padding, larger line-height',
        note: 'Every cell gets generous padding on all sides, not just top/bottom like "d" — a breathing-room table, not a compact one.',
        rules: [
          { selector: '.prose th,\n.prose td', css: ['padding: 0.95rem 1.15rem;', 'line-height: 1.6;'] },
        ],
      },
      {
        id: 'i',
        label: 'Borderless, spacing only',
        note: 'No lines anywhere, not even under the header — rows are separated by padding alone.',
        rules: [
          { selector: '.prose table', css: ['border-collapse: collapse;'] },
          { selector: '.prose th,\n.prose td', css: ['border: none;', 'padding: 0.6rem 0.75rem;'] },
          { selector: '.prose thead th', css: ['font-weight: 600;'] },
        ],
      },
      {
        id: 'j',
        label: 'Boxed in a card, shadow',
        note: 'The whole table sits inside a rounded, shadowed panel — distinct from "c"\'s flat bordered grid, which has no elevation or rounding.',
        rules: [
          {
            selector: '.prose table',
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 12px;',
              'border-collapse: separate;',
              'border-spacing: 0;',
              'overflow: hidden;',
              'box-shadow: 0 2px 8px -4px color-mix(in srgb, var(--color-fd-foreground) 18%, transparent);',
              'background: var(--color-fd-card);',
            ],
          },
          { selector: '.prose thead th', css: ['background: var(--color-fd-muted);'] },
        ],
      },
    ],
  },
  {
    key: 'cards',
    label: 'Card grids',
    why: '14 grids, 66 cards on 11 pages.',
    previewId: 'cards',
    variants: [
      { id: 'a', label: 'Bordered tile, accent border on hover (today)' },
      {
        id: 'b',
        label: 'Elevated, shadow grows on hover',
        note: 'A visible lift at rest, not just on hover — no border. Must target [data-card="true"]: fumadocs\' Heading component also stamps a bare `data-card` on every h2/h3 anchor and TOC link.',
        rules: [
          {
            selector: '[data-card="true"]',
            css: [
              'border-radius: 14px;',
              'border-color: transparent;',
              'box-shadow: 0 4px 14px -6px color-mix(in srgb, var(--color-fd-foreground) 20%, transparent);',
            ],
          },
          {
            selector: '[data-card="true"]:hover',
            css: [
              'box-shadow: 0 14px 34px -10px color-mix(in srgb, var(--color-fd-foreground) 30%, transparent);',
              'background-color: color-mix(in srgb, var(--color-fd-primary) 5%, var(--color-fd-background)) !important;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Compact list rows',
        note: 'Instead of a tile grid.',
        rules: [
          {
            selector: '.grid.grid-cols-2.gap-3',
            css: ['grid-template-columns: 1fr;'],
          },
          {
            selector: '[data-card="true"]',
            css: ['display: flex;', 'align-items: baseline;', 'gap: 1rem;', 'padding: 0.85rem 1.1rem;'],
          },
          {
            selector: '[data-card="true"] h3',
            css: ['flex: 0 0 15rem;', 'margin: 0 !important;'],
          },
          {
            selector: '[data-card="true"] > div:last-child',
            css: ['flex: 1;', 'margin: 0;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Accented top edge, tinted base',
        note: 'Tinted base background at rest, not just on hover. Must target [data-card="true"] — same reason as "b".',
        rules: [
          {
            selector: '[data-card="true"]',
            css: [
              'border-top: 3px solid var(--color-fd-primary);',
              'border-radius: 10px;',
              'background: color-mix(in srgb, var(--color-fd-primary) 4%, var(--color-fd-background));',
            ],
          },
          {
            selector: '[data-card="true"]:hover',
            css: [
              'background: color-mix(in srgb, var(--color-fd-primary) 4%, var(--color-fd-background)) !important;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Flat tile, no border',
        note: 'No border, no shadow at rest or on hover — just a tinted surface against the page background.',
        rules: [
          {
            selector: '[data-card="true"]',
            css: ['border-color: transparent;', 'border-radius: 10px;', 'background: var(--color-fd-muted);', 'box-shadow: none;'],
          },
          {
            selector: '[data-card="true"]:hover',
            css: ['background: color-mix(in srgb, var(--color-fd-primary) 6%, var(--color-fd-muted)) !important;'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Rests flat, lifts on hover',
        note: 'No shadow at rest, unlike "b" — the card only moves (translateY) and gains a shadow once hovered.',
        rules: [
          {
            selector: '[data-card="true"]',
            css: ['box-shadow: none;', 'transition: transform 0.15s ease, box-shadow 0.15s ease;'],
          },
          {
            selector: '[data-card="true"]:hover',
            css: [
              'transform: translateY(-4px);',
              'box-shadow: 0 10px 24px -8px color-mix(in srgb, var(--color-fd-foreground) 22%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'g',
        label: 'Icon-led, generated glyph chip',
        note: 'Real cards here carry no `icon` prop; a CSS-generated chip in front of the title stands in for one.',
        rules: [
          { selector: '[data-card="true"] h3', css: ['display: flex;', 'align-items: center;', 'gap: 0.6rem;'] },
          {
            selector: '[data-card="true"] h3::before',
            css: [
              "content: '';",
              'display: inline-block;',
              'width: 1.75rem;',
              'height: 1.75rem;',
              'flex: none;',
              'border-radius: 8px;',
              'background: color-mix(in srgb, var(--color-fd-primary) 18%, var(--color-fd-background));',
              'border: 1px solid color-mix(in srgb, var(--color-fd-primary) 35%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Dense grid, tight padding',
        note: 'Smaller gaps and padding than the default tile grid, for pages with many cards.',
        rules: [
          { selector: '.grid.grid-cols-2.gap-3', css: ['gap: 0.5rem;'] },
          { selector: '[data-card="true"]', css: ['padding: 0.65rem 0.75rem;', 'border-radius: 8px;'] },
          { selector: '[data-card="true"] h3', css: ['font-size: 0.8125rem;', 'margin-bottom: 0.15rem;'] },
        ],
      },
      {
        id: 'i',
        label: 'Borderless, hairline rule divider',
        note: 'No border, no background, no radius — a bottom hairline separates cards instead of a box around each.',
        rules: [
          {
            selector: '[data-card="true"]',
            css: ['border: none;', 'background: transparent;', 'border-radius: 0;', 'border-bottom: 1px solid var(--color-fd-border);', 'padding: 1rem 0.25rem;'],
          },
          { selector: '[data-card="true"]:hover', css: ['background: transparent !important;'] },
        ],
      },
      {
        id: 'j',
        label: 'Full-bleed rows, no radius',
        note: 'Single column, square corners, side borders removed — the grid reads as a continuous list instead of discrete tiles.',
        rules: [
          { selector: '.grid.grid-cols-2.gap-3', css: ['grid-template-columns: 1fr;', 'gap: 0;'] },
          {
            selector: '[data-card="true"]',
            css: ['border-radius: 0;', 'border-inline: none;', 'border-block: 1px solid var(--color-fd-border);', 'margin-top: -1px;', 'padding: 1.25rem 0.25rem;'],
          },
        ],
      },
    ],
  },
  {
    key: 'steps',
    label: 'Steps',
    why: 'Steps blocks appear on 3 pages (deploy/index, guides/ssl-dns, guides/hosting) — rare enough that a marker-shape or rail change should still read clearly with only 3-5 steps on screen.',
    previewId: 'steps',
    variants: [
      { id: 'a', label: 'Bordered circle marker (today)' },
      {
        id: 'b',
        label: 'Filled, coloured circle, more air',
        note: 'Accented connecting line, more air between steps.',
        rules: [
          {
            selector: '.fd-step:before',
            css: [
              'background-color: var(--color-fd-primary);',
              'color: var(--color-fd-primary-foreground);',
              'border: none;',
            ],
          },
          {
            selector: '.fd-steps',
            css: ['border-inline-start-color: var(--color-fd-primary);', 'border-inline-start-width: 2px;'],
          },
          { selector: '.fd-step', css: ['padding-bottom: 1.75rem;'] },
        ],
      },
      {
        id: 'c',
        label: 'Square chip marker',
        note: 'The round badge becomes a squared-off chip instead.',
        rules: [
          { selector: '.fd-step:before', css: ['border-radius: 6px;', 'background-color: var(--color-fd-muted);', 'color: var(--color-fd-foreground);', 'border: 1px solid var(--color-fd-border);'] },
        ],
      },
      {
        id: 'd',
        label: 'Bare number, no background',
        note: 'No circle, no chip — just a bold coloured digit floating in the gutter.',
        rules: [
          { selector: '.fd-step:before', css: ['background: transparent;', 'border: none;', 'color: var(--color-fd-primary);', 'font-weight: 700;', 'font-size: 1rem;'] },
        ],
      },
      {
        id: 'e',
        label: 'Thick rail, outlined marker',
        note: 'A 4px rail instead of 1px; the marker loses its fill for a plain outline.',
        rules: [
          { selector: '.fd-steps', css: ['border-inline-start-width: 4px;'] },
          { selector: '.fd-step:before', css: ['border: 2px solid var(--color-fd-border);', 'background: var(--color-fd-background);'] },
        ],
      },
      {
        id: 'f',
        label: 'Dashed accent rail, muted marker',
        note: 'The rail turns dashed and accent-coloured; the marker fills muted instead of staying bordered.',
        rules: [
          { selector: '.fd-steps', css: ['border-inline-start-color: var(--color-fd-primary);', 'border-inline-start-width: 2px;', 'border-inline-start-style: dashed;'] },
          { selector: '.fd-step:before', css: ['background: var(--color-fd-muted);', 'color: var(--color-fd-muted-foreground);', 'border: none;'] },
        ],
      },
      {
        id: 'g',
        label: 'Segmented dashed rail',
        note: 'The connecting line reads as separate dashes instead of one solid run, with extra air between steps.',
        rules: [
          { selector: '.fd-steps', css: ['border-inline-start-style: dashed;', 'border-inline-start-width: 2px;'] },
          { selector: '.fd-step', css: ['padding-bottom: 2.25rem;'] },
        ],
      },
      {
        id: 'h',
        label: 'Bold step titles, tighter tracking',
        note: 'Targets whichever element leads a step (heading or lead paragraph) and adds weight without resizing a real heading — a relative em bump would shrink it, since it overrides the heading\'s own larger base size.',
        rules: [
          { selector: '.fd-step > :first-child', css: ['font-weight: 800;', 'letter-spacing: -0.015em;'] },
        ],
      },
      {
        id: 'i',
        label: 'Deep indent, wide gutter',
        note: 'The whole gutter — rail, marker and padding before the text — widens.',
        rules: [
          { selector: '.fd-steps', css: ['padding-inline-start: calc(var(--spacing) * 10);', 'margin-inline-start: calc(var(--spacing) * 3);'] },
        ],
      },
      {
        id: 'j',
        label: 'Tight indent, small marker',
        note: 'Opposite end of the gutter axis from "i": a smaller marker sits closer to the rail and the text starts sooner.',
        rules: [
          { selector: '.fd-steps', css: ['padding-inline-start: calc(var(--spacing) * 3);', 'margin-inline-start: 0;'] },
          { selector: '.fd-step:before', css: ['width: 1.25rem;', 'height: 1.25rem;', 'font-size: 0.75rem;', 'background: transparent;', 'border: 1px solid var(--color-fd-border);', 'inset-inline-start: calc(var(--spacing) * -3);'] },
        ],
      },
    ],
  },
  {
    key: 'blockquote',
    label: 'Blockquotes',
    why: 'Exactly one blockquote on the whole site — two lines, changelog.mdx only. The rarest element measured; genuinely distinct looks run out around five before further variants would differ only by colour or spacing nobody could compare on a single two-line quote.',
    previewId: 'blockquote',
    variants: [
      { id: 'a', label: 'Italic text, 4px border-left (today)' },
      {
        id: 'b',
        label: 'Tinted quote card, accent rule, no italics',
        note: 'Reads as a callout-adjacent aside instead of a typographic quotation.',
        rules: [
          {
            selector: '.prose blockquote',
            css: [
              'font-style: normal;',
              'background: var(--color-fd-muted);',
              'border-left: 3px solid var(--color-fd-primary);',
              'border-radius: 0 8px 8px 0;',
              'padding: 0.75rem 1rem;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Oversized quote mark, no rule',
        note: 'A decorative opening-quote glyph stands in for the border; the text itself drops italics.',
        rules: [
          {
            selector: '.prose blockquote',
            css: ['font-style: normal;', 'border: none;', 'padding-left: 0;', 'padding-top: 1.75rem;', 'position: relative;'],
          },
          {
            selector: '.prose blockquote::before',
            css: [
              "content: '\\201C';",
              'position: absolute;',
              'top: -0.5rem;',
              'left: 0;',
              'font-size: 2.75rem;',
              'line-height: 1;',
              'font-family: Georgia, serif;',
              'color: color-mix(in srgb, var(--color-fd-primary) 55%, var(--color-fd-muted-foreground));',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Boxed card, centered text',
        note: 'A full border on every side instead of just the left, text centered like a pulled testimonial.',
        rules: [
          {
            selector: '.prose blockquote',
            css: [
              'font-style: normal;',
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 10px;',
              'padding: 1rem 1.25rem;',
              'background: var(--color-fd-card);',
              'text-align: center;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Quiet, borderless, muted',
        note: 'No border, no fill — just muted colour and italics, quieter than the default.',
        rules: [
          {
            selector: '.prose blockquote',
            css: ['border: none;', 'padding-left: 0;', 'font-style: italic;', 'color: var(--color-fd-muted-foreground);', 'font-size: 0.95em;'],
          },
        ],
      },
    ],
  },
];

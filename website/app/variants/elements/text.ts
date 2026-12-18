// Theme lab elements — text. One module per owner group so several editors
// can work at once without colliding in a single file; config.ts assembles
// them into ELEMENTS in the order the picker shows.
//
// Variant `a` is always today's look and carries no `rules`. Ids are letters
// from VARIANT_IDS in order, with no gaps, and NEVER renumbered: picks are
// stored against them.
import type { ElementConfig } from '../config';

export const TEXT_ELEMENTS: ElementConfig[] = [
  {
    key: 'code',
    label: 'Inline code',
    why: 'Inline code spans appear roughly 5,000–7,000 times, on every page.',
    previewId: 'code',
    variants: [
      { id: 'a', label: 'Colour only, no box (today)' },
      {
        id: 'b',
        label: 'Soft tint pill, no border',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--color-fd-muted) !important;',
              'border: none !important;',
              'padding: 0.05em 0.4em !important;',
              'border-radius: 5px;',
              'font-size: 0.86em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Boxed, bordered, semibold',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--color-fd-muted) !important;',
              'border: 1px solid var(--color-fd-border) !important;',
              'padding: 0.05em 0.45em !important;',
              'border-radius: 6px;',
              'font-weight: 600;',
              'font-size: 0.82em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Plain mono, no colour, underline',
        note: 'Full text size, hairline dotted underline instead of a colour change.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: none !important;',
              'border: none !important;',
              'padding: 0 !important;',
              'font-size: 1em;',
              'color: inherit;',
              'font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);',
              'border-bottom: 1px dotted var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Outline only, no fill',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: none !important;',
              'border: 1px solid var(--color-fd-primary) !important;',
              'padding: 0.05em 0.35em !important;',
              'border-radius: 3px;',
              'font-size: 0.85em;',
              'color: var(--color-fd-primary);',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Full pill, bold border',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: none !important;',
              'border: 1.5px solid var(--color-fd-border) !important;',
              'padding: 0.1em 0.6em !important;',
              'border-radius: 999px;',
              'font-weight: 600;',
              'font-size: 0.85em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'g',
        label: 'Oversized tint, bigger than body',
        note: 'Runs larger than the surrounding text instead of shrinking to fit it.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--color-fd-muted) !important;',
              'border: none !important;',
              'padding: 0.1em 0.4em !important;',
              'border-radius: 8px;',
              'font-size: 1.05em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Inverted solid chip',
        note: 'Fills with the foreground colour and flips the text, like a tag rather than a quote.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--color-fd-foreground) !important;',
              'border: none !important;',
              'padding: 0.05em 0.4em !important;',
              'border-radius: 4px;',
              'font-weight: 600;',
              'font-size: 0.82em;',
              'color: var(--color-fd-background) !important;',
            ],
          },
        ],
      },
      {
        id: 'i',
        label: 'Leading chevron, no box',
        note: 'A small accent-coloured marker sits before each span instead of a background.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: none !important;',
              'border: none !important;',
              'padding: 0 !important;',
              'font-size: 0.88em;',
              'color: var(--color-fd-foreground);',
            ],
          },
          {
            selector: ".prose :not(pre) > code::before",
            css: [
              "content: '›';",
              'color: var(--color-fd-primary);',
              'margin-right: 0.15em;',
              'font-weight: 700;',
            ],
          },
        ],
      },
      {
        id: 'j',
        label: 'Solid underline, semibold, no fill',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: none !important;',
              'border: none !important;',
              'padding: 0 !important;',
              'font-size: 0.92em;',
              'font-weight: 600;',
              'color: var(--color-fd-primary);',
              'border-bottom: 1.5px solid var(--color-fd-primary);',
            ],
          },
        ],
      },
      {
        id: 'k',
        label: 'Soft accent tint, accent text',
        note: 'The orange wash already used behind the nav active row (--rt-accent-bg), so code reads as the same family as the rest of the accent, not a second colour.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--rt-accent-bg) !important;',
              'border: none !important;',
              'padding: 0.1em 0.38em !important;',
              'border-radius: 5px;',
              'font-size: 0.87em;',
              'color: var(--color-fd-primary);',
            ],
          },
        ],
      },
      {
        id: 'l',
        label: 'Soft accent tint, body text',
        note: 'Same wash as k with foreground text: the tint alone marks the span, so a code-dense paragraph does not turn orange.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--rt-accent-bg) !important;',
              'border: none !important;',
              'padding: 0.1em 0.38em !important;',
              'border-radius: 5px;',
              'font-size: 0.87em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
      {
        id: 'm',
        label: 'Soft tint, hairline edge',
        note: 'Neutral wash plus a border one step darker: the edge keeps adjacent code spans apart where two sit side by side.',
        rules: [
          {
            selector: '.prose :not(pre) > code',
            css: [
              'background: var(--color-fd-muted) !important;',
              'border: 1px solid var(--color-fd-border) !important;',
              'padding: 0.05em 0.36em !important;',
              'border-radius: 5px;',
              'font-size: 0.86em;',
              'color: var(--color-fd-foreground);',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'codeblock',
    label: 'Code blocks',
    why: '554 fenced code blocks; ~490 bash/console, exactly 1 titled — untitled must read well with no header bar.',
    previewId: 'codeblock',
    variants: [
      { id: 'a', label: 'Card surface, border, rounded (today)' },
      {
        id: 'b',
        label: 'Flat, no border, square corners',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--color-fd-background) !important;',
              'border-width: 0;',
              'border-radius: 0;',
              'box-shadow: none;',
            ],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: ['border-bottom-color: var(--color-fd-border);', 'padding-inline: 0;'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Sharp corners, coloured top accent',
        note: 'Stands in for a header bar on untitled blocks; a real title gets a tightened, mono-weight bar.',
        rules: [
          {
            selector: 'figure.shiki',
            css: ['border-radius: 4px;', 'border-top: 3px solid var(--color-fd-primary);'],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: ['height: 2.25rem;', 'font-weight: 600;'],
          },
          {
            selector: 'figure.shiki > div.border-b figcaption',
            css: [
              'font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Framed panel, left accent bar',
        note: 'Bigger radius; a real title gets a tinted bar flush with the rounded top.',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'border: 1.5px solid var(--color-fd-border);',
              'border-left: 4px solid var(--color-fd-primary);',
              'border-radius: 14px;',
              'background-color: var(--rt-code-bg) !important;',
            ],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: ['background: var(--color-fd-muted);', 'border-bottom: none;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Shadowed card, no border',
        note: 'Elevation carries the surface instead of a border line.',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--rt-code-bg) !important;',
              'border-width: 0 !important;',
              'border-radius: 10px;',
              'box-shadow: 0 6px 20px color-mix(in srgb, var(--color-fd-foreground) 14%, transparent);',
            ],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: ['border-bottom-color: var(--color-fd-border);'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Inset well, sunken surface',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--color-fd-muted) !important;',
              'border-width: 0 !important;',
              'border-radius: 8px;',
              'box-shadow: inset 0 1px 4px color-mix(in srgb, var(--color-fd-foreground) 18%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'g',
        label: 'Heavy double-weight outline',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--rt-code-bg) !important;',
              'border: 2px solid var(--color-fd-border) !important;',
              'border-radius: 0;',
              'box-shadow: none;',
            ],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: ['border-bottom-width: 2px;'],
          },
        ],
      },
      {
        id: 'h',
        label: 'Tinted header bar, rounded panel',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 10px;',
              'background-color: var(--rt-code-bg) !important;',
            ],
          },
          {
            selector: 'figure.shiki > div.border-b',
            css: [
              'background: color-mix(in srgb, var(--color-fd-primary) 14%, var(--color-fd-background));',
              'border-bottom: none;',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'i',
        label: 'Larger mono size, flush background',
        note: 'Bumps the code type a notch for readability; the panel matches the page instead of sitting on its own surface.',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--color-fd-background) !important;',
              'border-width: 0 !important;',
              'border-radius: 12px;',
            ],
          },
          {
            selector: 'figure.shiki pre,\nfigure.shiki code',
            css: ['font-size: 0.95em !important;', 'line-height: 1.7;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Flush, thick accent underline',
        rules: [
          {
            selector: 'figure.shiki',
            css: [
              'background-color: var(--color-fd-background) !important;',
              'border-width: 0 !important;',
              'border-radius: 0;',
              'border-bottom: 4px solid var(--color-fd-primary) !important;',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'heading',
    label: 'Headings (h2 / h3)',
    why: '296 h2s, 274 h3s, 122 h4s (command pages).',
    previewId: 'heading',
    variants: [
      { id: 'a', label: 'Plain, tight tracking (today)' },
      {
        id: 'b',
        label: 'Hairline rule under h2',
        note: 'The rule sits a full line below the text and is mixed toward the background, so it separates sections instead of underlining the words.',
        rules: [
          {
            selector: '.prose h2',
            css: [
              'padding-bottom: 0.75rem;',
              'border-bottom: 1px solid color-mix(in srgb, var(--color-fd-border) 60%, transparent);',
              'margin-bottom: 1.25rem;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Bigger, bolder, more space above',
        note: 'The reference-entry h3 (immediately followed by PropertyMeta) keeps its own dedicated demotion rule regardless of this pick.',
        rules: [
          {
            selector: '.prose h2',
            css: ['font-size: 1.5rem;', 'font-weight: 700;', 'margin-top: 3rem;'],
          },
          {
            selector: '.prose h3:not(:has(+ .fd-property-meta))',
            css: ['font-size: 1.125rem;', 'font-weight: 650;', 'margin-top: 2.25rem;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Compact and quiet',
        note: 'For dense reference pages. The PropertyMeta-adjacent h3 keeps its own demotion rule regardless of this pick.',
        rules: [
          {
            selector: '.prose h2',
            css: [
              'font-size: 1.0625rem;',
              'font-weight: 600;',
              'letter-spacing: 0.01em;',
              'margin-top: 1.75rem;',
            ],
          },
          {
            selector: '.prose h3:not(:has(+ .fd-property-meta))',
            css: [
              'font-size: 0.95rem;',
              'font-weight: 600;',
              'margin-top: 1.5rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Hairline rule above h2, not below',
        rules: [
          {
            selector: '.prose h2',
            css: [
              'border-top: 1px solid var(--color-fd-border);',
              'padding-top: 1rem;',
              'margin-top: 2.5rem;',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Accent-coloured h2, uppercase h3 eyebrow',
        note: 'The PropertyMeta-adjacent h3 keeps its own demotion rule regardless of this pick.',
        rules: [
          {
            selector: '.prose h2',
            css: ['color: var(--color-fd-primary);'],
          },
          {
            selector: '.prose h3:not(:has(+ .fd-property-meta))',
            css: [
              'text-transform: uppercase;',
              'letter-spacing: 0.08em;',
              'font-size: 0.85rem;',
              'font-weight: 700;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'g',
        label: 'Hanging colour bar beside h2',
        rules: [
          {
            selector: '.prose h2',
            css: ['position: relative;', 'padding-left: 1rem;'],
          },
          {
            selector: '.prose h2::before',
            css: [
              "content: '';",
              'position: absolute;',
              'left: 0;',
              'top: 0.15em;',
              'bottom: 0.15em;',
              'width: 3px;',
              'background: var(--color-fd-primary);',
              'border-radius: 2px;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Wide tracking, lighter weight',
        rules: [
          {
            selector: '.prose h2',
            css: [
              'letter-spacing: 0.03em;',
              'font-weight: 500;',
              'margin-top: 3.5rem;',
              'margin-bottom: 1rem;',
            ],
          },
          {
            selector: '.prose h3:not(:has(+ .fd-property-meta))',
            css: ['letter-spacing: 0.02em;', 'font-weight: 500;', 'margin-top: 2.5rem;'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Framed h2, rules above and below',
        rules: [
          {
            selector: '.prose h2',
            css: [
              'border-top: 1px solid var(--color-fd-border);',
              'border-bottom: 1px solid var(--color-fd-border);',
              'padding-block: 0.6rem;',
              'margin-top: 2.75rem;',
            ],
          },
        ],
      },
      {
        id: 'j',
        label: 'Bold h2, pill-tag h3 eyebrow',
        note: 'The PropertyMeta-adjacent h3 keeps its own demotion rule regardless of this pick.',
        rules: [
          {
            selector: '.prose h2',
            css: ['font-weight: 650;', 'font-size: 1.375rem;'],
          },
          {
            selector: '.prose h3:not(:has(+ .fd-property-meta))',
            css: [
              'display: inline-block;',
              'background: var(--color-fd-muted);',
              'padding: 0.2rem 0.6rem;',
              'border-radius: 999px;',
              'font-size: 0.8rem;',
              'text-transform: uppercase;',
              'letter-spacing: 0.05em;',
              'font-weight: 700;',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'links',
    label: 'Links in prose',
    why: '739 links inside page prose across 65 of the 74 pages — second only to inline code as the most common clickable thing on a page.',
    previewId: 'links',
    variants: [
      { id: 'a', label: 'Accent colour, translucent border-bottom (today)' },
      {
        id: 'b',
        label: 'Full underline, same weight',
        note: 'Colour stays the same; a solid underline carries "clickable" instead of a border.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'text-decoration: underline;',
              'text-decoration-color: color-mix(in srgb, var(--color-fd-primary) 55%, transparent);',
              'text-underline-offset: 3px;',
              'border-bottom: none;',
            ],
          },
          {
            selector: ".prose a:not([data-card]):hover",
            css: ['text-decoration-color: var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Bold weight, underline only on hover',
        note: 'Quiet at rest — the heavier weight is the only cue until the pointer arrives.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: ['font-weight: 600;', 'text-decoration: none;', 'border-bottom: none;'],
          },
          {
            selector: ".prose a:not([data-card]):hover",
            css: ['text-decoration: underline;', 'text-underline-offset: 3px;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Muted dotted underline, accent only on hover',
        note: 'Reads like a footnote reference at rest; the accent colour only appears on interaction.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: ['color: inherit;', 'border-bottom: 1px dotted var(--color-fd-muted-foreground);'],
          },
          {
            selector: ".prose a:not([data-card]):hover",
            css: ['color: var(--color-fd-primary);', 'border-bottom: 1px solid var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Dashed underline, offset',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'color: var(--color-fd-primary);',
              'text-decoration: underline;',
              'text-decoration-style: dashed;',
              'text-decoration-color: var(--color-fd-primary);',
              'text-underline-offset: 4px;',
              'border-bottom: none;',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Tinted background pill',
        note: 'A soft accent fill carries "clickable" instead of any line under the text.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'color: var(--color-fd-primary);',
              'background: var(--rt-accent-bg);',
              'padding: 0.05em 0.35em;',
              'border-radius: 5px;',
              'text-decoration: none;',
              'border-bottom: none;',
            ],
          },
          {
            selector: ".prose a:not([data-card]):hover",
            css: ['background: color-mix(in srgb, var(--color-fd-primary) 26%, transparent);'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Thick solid underline, body colour',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'color: inherit;',
              'text-decoration: underline;',
              'text-decoration-thickness: 2px;',
              'text-decoration-color: var(--color-fd-primary);',
              'text-underline-offset: 2px;',
              'border-bottom: none;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Invisible at rest, revealed on hover',
        note: 'No colour or line until the pointer arrives — the link reads as plain prose at rest.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: ['color: inherit;', 'text-decoration: none;', 'border-bottom: none;'],
          },
          {
            selector: ".prose a:not([data-card]):hover",
            css: [
              'color: var(--color-fd-primary);',
              'text-decoration: underline;',
              'text-underline-offset: 3px;',
            ],
          },
        ],
      },
      {
        id: 'i',
        label: 'Muted grey, external-link arrow',
        note: 'Colour is quiet grey rather than the accent; an arrow glyph marks links that leave the site, internal links stay unmarked.',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'color: var(--color-fd-muted-foreground);',
              'font-weight: 500;',
              'text-decoration: none;',
              'border-bottom: none;',
            ],
          },
          {
            selector: '.prose a:not([data-card])[href^="http"]::after',
            css: ["content: ' ↗';", 'font-size: 0.85em;', 'opacity: 0.7;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Double underline, accent colour',
        rules: [
          {
            selector: ".prose a:not([data-card])",
            css: [
              'color: var(--color-fd-primary);',
              'text-decoration: underline;',
              'text-decoration-style: double;',
              'text-decoration-color: color-mix(in srgb, var(--color-fd-primary) 45%, transparent);',
              'border-bottom: none;',
            ],
          },
        ],
      },
    ],
  },
];

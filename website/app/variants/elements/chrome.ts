// Theme lab elements — chrome. One module per owner group so several editors
// can work at once without colliding in a single file; config.ts assembles
// them into ELEMENTS in the order the picker shows.
//
// Variant `a` is always today's look and carries no `rules`. Ids are letters
// from VARIANT_IDS in order, with no gaps, and NEVER renumbered: picks are
// stored against them.
import type { ElementConfig } from '../config';

export const CHROME_ELEMENTS: ElementConfig[] = [
  {
    key: 'toc',
    label: 'Right-hand table of contents',
    why: 'TOC runs as deep as 56, 40, 37 entries on the densest command pages.',
    previewId: 'toc',
    variants: [
      { id: 'a', label: 'Thumb-track line (today)' },
      {
        id: 'b',
        label: 'Minimal list, left border on active',
        note: 'Uses box-shadow, not border/padding, so each item\'s real depth indentation — load-bearing on a 50+ entry command-page TOC — is untouched.',
        rules: [
          { selector: '#nd-toc svg', css: ['display: none;'] },
          { selector: '#nd-toc a', css: ['box-shadow: inset 2px 0 0 0 transparent;'] },
          {
            selector: "#nd-toc a[data-active='true']",
            css: [
              'box-shadow: inset 2px 0 0 0 var(--color-fd-primary);',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Compact, no icon',
        note: 'Tighter rows, smaller type, no "On this page" icon, a quieter (not removed) thumb track so dense TOCs fit without scrolling.',
        rules: [
          {
            selector: '#nd-toc a',
            css: ['padding-block: 0.2rem !important;', 'font-size: 0.8rem;'],
          },
          { selector: '#nd-toc h3 svg', css: ['display: none;'] },
          { selector: '#nd-toc svg', css: ['opacity: 0.35;'] },
        ],
      },
      {
        id: 'd',
        label: 'Filled pill on the active item',
        note: 'Only block/inline-end padding is touched, so real depth indentation (the inline-start padding fumadocs computes per heading level) survives.',
        rules: [
          { selector: '#nd-toc svg', css: ['display: none;'] },
          {
            selector: '#nd-toc a',
            css: [
              'border-radius: 6px;',
              'padding-block: 0.3rem !important;',
              'padding-inline-end: 0.6rem !important;',
            ],
          },
          {
            selector: "#nd-toc a[data-active='true']",
            css: [
              'background: var(--rt-accent-bg);',
              'color: var(--color-fd-primary);',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Accent dot markers, no track line',
        note: 'Replaces the thumb-track line with a small dot beside each entry; the active entry gets a larger, filled accent dot.',
        rules: [
          { selector: '#nd-toc svg', css: ['display: none;'] },
          { selector: '#nd-toc a', css: ['position: relative;'] },
          {
            selector: '#nd-toc a::before',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -0.85rem;',
              'top: 0.9em;',
              'width: 5px;',
              'height: 5px;',
              'border-radius: 999px;',
              'background: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: "#nd-toc a[data-active='true']::before",
            css: ['background: var(--color-fd-primary);', 'width: 7px;', 'height: 7px;'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Roomier rows, larger type',
        note: 'Bigger text and taller rows for a TOC that is read, not just scanned.',
        rules: [
          {
            selector: '#nd-toc a',
            css: ['font-size: 0.95rem;', 'padding-block: 0.45rem !important;', 'line-height: 1.5;'],
          },
          { selector: '#nd-toc h3', css: ['font-size: 0.95rem;'] },
        ],
      },
      {
        id: 'g',
        label: 'Uppercase label, ruled off from the list',
        note: '"On this page" becomes a small-caps eyebrow with a hairline underneath, separating it from the entries.',
        rules: [
          {
            selector: '#nd-toc h3',
            css: [
              'text-transform: uppercase;',
              'letter-spacing: 0.08em;',
              'font-size: 0.7rem;',
              'padding-bottom: 0.6rem;',
              'border-bottom: 1px solid var(--color-fd-border);',
            ],
          },
          { selector: '#nd-toc h3 svg', css: ['display: none;'] },
        ],
      },
      {
        id: 'h',
        label: 'No chrome at all',
        note: 'No icon, no track, no "On this page" label — just the entries, the active one marked by weight alone.',
        rules: [
          { selector: '#nd-toc svg', css: ['display: none;'] },
          { selector: '#nd-toc h3', css: ['display: none;'] },
          {
            selector: "#nd-toc a[data-active='true']",
            css: ['color: var(--color-fd-foreground);', 'font-weight: 600;'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Indented rail, set in from the edge',
        note: 'The whole list shifts right behind a left rule, instead of sitting flush with the page edge.',
        rules: [
          {
            selector: '#nd-toc > div',
            css: ['border-inline-start: 2px solid var(--color-fd-border);', 'padding-inline-start: 0.75rem;'],
          },
          { selector: '#nd-toc svg', css: ['opacity: 0;'] },
        ],
      },
      {
        id: 'j',
        label: 'Boxed panel',
        note: 'The whole TOC sits inside its own bordered, tinted card instead of floating in the margin.',
        rules: [
          {
            selector: '#nd-toc',
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 10px;',
              'padding-inline: 0.85rem;',
              'background: var(--color-fd-card);',
            ],
          },
          {
            selector: '#nd-toc h3',
            css: ['border-bottom: 1px solid var(--color-fd-border);', 'padding-bottom: 0.6rem;', 'margin-bottom: 0.4rem;'],
          },
          { selector: '#nd-toc svg', css: ['opacity: 0.5;'] },
        ],
      },
    ],
  },
  {
    key: 'sidebar',
    label: 'Left sidebar',
    why: '6 named sections cover all 74 pages; Commands alone holds 28 of them — more pages than the other five sections combined.',
    previewId: 'sidebar',
    variants: [
      { id: 'a', label: 'Tinted fill on the active item, comfortable rows (today)' },
      {
        id: 'b',
        label: 'Compact rows',
        note: 'Tighter padding and smaller type so a 28-item section like Commands shows more of itself before scrolling.',
        rules: [
          {
            selector: '#nd-sidebar a[data-active]',
            css: ['padding-block: 0.3rem !important;', 'font-size: 0.8125rem;'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Left accent bar on the active item, ruled sections',
        note: 'A bar instead of a fill reads clearer against 6 back-to-back sections; a hairline marks where each section starts.',
        rules: [
          { selector: '#nd-sidebar a[data-active]', css: ['border-radius: 0;'] },
          {
            selector: "#nd-sidebar a[data-active='true']",
            css: [
              'background: transparent !important;',
              'border-inline-start: 2px solid var(--color-fd-primary);',
              'padding-inline-start: calc(0.5rem - 2px);',
            ],
          },
          {
            selector: '#nd-sidebar a:has(svg.lucide-chevron-down)',
            css: ['border-top: 1px solid var(--color-fd-border);', 'margin-top: 0.35rem;', 'padding-top: 0.6rem;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Pill active item, dashed rule between sections',
        note: 'The active item becomes a rounded chip instead of a full-width fill; a dashed rule marks each section break.',
        rules: [
          {
            selector: "#nd-sidebar a[data-active='true']",
            css: ['border-radius: 999px;', 'background: var(--rt-accent-bg) !important;'],
          },
          {
            selector: '#nd-sidebar a:has(svg.lucide-chevron-down)',
            css: ['border-top: 1px dashed var(--color-fd-border);', 'margin-top: 0.4rem;', 'padding-top: 0.65rem;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Indented list, set in from the edge',
        note: 'Every item gets a fixed left margin, pulling the whole list in from the panel edge rather than sitting flush.',
        rules: [{ selector: '#nd-sidebar a', css: ['margin-inline-start: 0.4rem;'] }],
      },
      {
        id: 'f',
        label: 'Roomier rows, larger type',
        rules: [
          {
            selector: '#nd-sidebar a[data-active]',
            css: ['padding-block: 0.65rem !important;', 'font-size: 0.9375rem;'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Accent-colored folder chevrons',
        rules: [
          {
            selector: '#nd-sidebar svg.lucide-chevron-down',
            css: ['color: var(--color-fd-primary);', 'width: 18px;', 'height: 18px;'],
          },
        ],
      },
      {
        id: 'h',
        label: 'Boxed sidebar panel',
        note: 'A full border and a soft shadow set the column apart as its own panel instead of a flush strip.',
        rules: [
          {
            selector: '#nd-sidebar',
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 0 12px 12px 0;',
              'box-shadow: 2px 0 12px -6px color-mix(in srgb, var(--color-fd-foreground) 15%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'i',
        label: 'Flush column, no border',
        note: 'The column loses its edge border and card tint, blending into the page instead of standing apart from it.',
        rules: [
          {
            selector: '#nd-sidebar',
            css: ['border-inline-end: none !important;', 'background: var(--color-fd-background) !important;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Hairline rows, underline on active',
        note: 'Every row gets a bottom hairline; the active item drops its fill for an underline instead.',
        rules: [
          {
            selector: '#nd-sidebar a[data-active]',
            css: ['border-bottom: 1px solid color-mix(in srgb, var(--color-fd-border) 70%, transparent);', 'border-radius: 0;'],
          },
          {
            selector: "#nd-sidebar a[data-active='true']",
            css: ['background: transparent !important;', 'box-shadow: inset 0 -2px 0 0 var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'k',
        label: 'Sidebar on the right, TOC swaps to the left',
        note: 'The two columns trade places outright: sidebar takes the gutter TOC used to own, TOC takes the one sidebar used to own — neither stacks on top of the other.',
        rules: [
          {
            // Collapsing slides the column out by the LEFT edge, which leaves a
            // right-hand sidebar fully on screen while the layout believes it is
            // gone. Measured: x stays 997 with `data-sidebar-collapsed` set.
            selector: '#nd-docs-layout[data-sidebar-collapsed] #nd-sidebar',
            css: ['transform: translateX(100%) !important;'],
          },
          {
            selector: '#nd-docs-layout',
            css: [
              'grid-template-areas: "toc toc header sidebar sidebar" "toc toc toc-popover sidebar sidebar" "toc toc tabs sidebar sidebar" "toc toc main sidebar sidebar" !important;',
              'grid-template-columns: minmax(min-content, 1fr) var(--fd-toc-width) minmax(0, calc(var(--fd-layout-width,97rem) - var(--fd-sidebar-width) - var(--fd-toc-width))) var(--fd-sidebar-col) minmax(min-content, 1fr) !important;',
            ],
          },
          {
            selector: '#nd-sidebar',
            css: [
              'border-inline-end: none !important;',
              'border-inline-start: 1px solid var(--color-fd-border) !important;',
              'align-items: flex-start !important;',
            ],
          },
        ],
      },
      {
        id: 'l',
        label: 'Sidebar on the right, TOC stays on the right too',
        note: "TOC keeps its column next to main; sidebar becomes a second right-hand rail further out — the reader picks which side holds navigation instead of the layout swapping both.",
        rules: [
          {
            // Collapsing slides the column out by the LEFT edge, which leaves a
            // right-hand sidebar fully on screen while the layout believes it is
            // gone. Measured: x stays 997 with `data-sidebar-collapsed` set.
            selector: '#nd-docs-layout[data-sidebar-collapsed] #nd-sidebar',
            css: ['transform: translateX(100%) !important;'],
          },
          {
            selector: '#nd-docs-layout',
            css: [
              'grid-template-areas: ". header toc sidebar sidebar" ". toc-popover toc sidebar sidebar" ". tabs toc sidebar sidebar" ". main toc sidebar sidebar" !important;',
              'grid-template-columns: minmax(min-content, 1fr) minmax(0, calc(var(--fd-layout-width,97rem) - var(--fd-sidebar-width) - var(--fd-toc-width))) var(--fd-toc-width) var(--fd-sidebar-col) minmax(min-content, 1fr) !important;',
            ],
          },
          {
            selector: '#nd-sidebar',
            css: [
              'border-inline-end: none !important;',
              'border-inline-start: 1px solid var(--color-fd-border) !important;',
              'align-items: flex-start !important;',
            ],
          },
        ],
      },
      {
        id: 'm',
        label: 'Detached floating panel',
        note: 'Inset 12px from every edge with its own rounded corners and shadow, so the column reads as a card resting on the page instead of a flush strip bolted to it.',
        rules: [
          {
            selector: '#nd-sidebar',
            css: [
              'inset-inline: 0.75rem !important;',
              'inset-block: 0.75rem !important;',
              'width: auto !important;',
              'border-inline: 1px solid var(--color-fd-border) !important;',
              'border-block: 1px solid var(--color-fd-border) !important;',
              'border-radius: 14px !important;',
              'box-shadow: 0 16px 32px -16px color-mix(in srgb, var(--color-fd-foreground) 28%, transparent);',
              'background: var(--color-fd-card) !important;',
            ],
          },
          { selector: '#nd-sidebar > *', css: ['width: 100% !important;'] },
        ],
      },
      {
        id: 'n',
        label: 'Narrow column, 220px',
        note: '48px narrower than today, handed straight to the 729px prose column — reclaims width without hiding any of the 6 sections.',
        rules: [
          {
            selector: '#nd-docs-layout',
            css: ['--fd-sidebar-width: clamp(0px, (100vw - 767.98px) * 9999, 220px) !important;'],
          },
          { selector: '#nd-sidebar > *', css: ['width: 220px !important;'] },
        ],
      },
      {
        id: 'o',
        label: 'Wide column, 316px',
        note: "48px wider than today, so a Commands entry like `fmx compose exec --service` stops truncating against the panel edge.",
        rules: [
          {
            selector: '#nd-docs-layout',
            css: ['--fd-sidebar-width: clamp(0px, (100vw - 767.98px) * 9999, 316px) !important;'],
          },
          { selector: '#nd-sidebar > *', css: ['width: 316px !important;'] },
        ],
      },
    ],
  },
  {
    key: 'pageheader',
    label: 'Page header block',
    why: 'Every one of 74 pages opens with this block — title, the breadcrumb back to its section, and the copy-markdown row — before any body content loads.',
    previewId: 'pageheader',
    variants: [
      { id: 'a', label: 'Plain title, muted breadcrumb, bare button row (today)' },
      {
        id: 'b',
        label: 'Bigger bold title, framed copy row',
        note: 'A larger title and a hairline under the copy/view buttons set the block apart from the body that follows.',
        rules: [
          { selector: '#nd-page h1', css: ['font-size: 2.25em;', 'letter-spacing: -0.02em;'] },
          { selector: '#nd-page h1 + div', css: ['border-top: 1px solid var(--color-fd-border);', 'padding-top: 0.75rem;'] },
        ],
      },
      {
        id: 'c',
        label: 'Compact title, eyebrow-caps breadcrumb',
        note: 'A smaller, lighter title with the breadcrumb set in small caps above it reads as a magazine-style eyebrow.',
        rules: [
          { selector: '#nd-page h1', css: ['font-size: 1.4em;', 'font-weight: 500;'] },
          {
            selector: '#nd-page div:has(+ h1)',
            css: ['text-transform: uppercase;', 'font-size: 0.7rem;', 'letter-spacing: 0.06em;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Accent-coloured last crumb, toolbar copy row',
        note: 'The crumb for the current section picks up the accent colour; the copy/view buttons get a bordered toolbar grouping.',
        rules: [
          {
            selector: "#nd-page div:has(+ h1) a:last-child, #nd-page div:has(+ h1) span:last-child",
            css: ['color: var(--color-fd-primary) !important;', 'font-weight: 600;'],
          },
          {
            selector: '#nd-page h1 + div',
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 8px;',
              'padding: 0.4rem 0.6rem;',
              'width: fit-content;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Eyebrow dot, bigger title',
        note: 'The breadcrumb becomes an accent-coloured eyebrow with a leading dot instead of a plain muted line.',
        rules: [
          {
            selector: '#nd-page div:has(+ h1)',
            css: [
              'display: flex;',
              'align-items: center;',
              'gap: 0.4rem;',
              'color: var(--color-fd-primary);',
              'font-weight: 600;',
              'font-size: 0.75rem;',
              'letter-spacing: 0.04em;',
              'text-transform: uppercase;',
            ],
          },
          {
            selector: '#nd-page div:has(+ h1)::before',
            css: [
              "content: '';",
              'width: 6px;',
              'height: 6px;',
              'border-radius: 999px;',
              'background: var(--color-fd-primary);',
            ],
          },
          { selector: '#nd-page div:has(+ h1) a', css: ['color: inherit;'] },
          { selector: '#nd-page h1', css: ['font-size: 1.9em;'] },
        ],
      },
      {
        id: 'f',
        label: 'Hero title, no breadcrumb',
        note: 'The breadcrumb is dropped entirely; the title alone carries the top of the page, set much larger.',
        rules: [
          { selector: '#nd-page div:has(+ h1)', css: ['display: none;'] },
          { selector: '#nd-page h1', css: ['font-size: 2.5em;', 'font-weight: 800;', 'letter-spacing: -0.025em;'] },
        ],
      },
      {
        id: 'g',
        label: 'Right-aligned action row',
        note: 'The copy/view buttons move to the end of the row instead of trailing the title on the left.',
        rules: [{ selector: '#nd-page h1 + div', css: ['justify-content: flex-end;'] }],
      },
      {
        id: 'h',
        label: 'Quiet monochrome header',
        note: 'The breadcrumb drops its accent colour entirely and the title loses weight, so nothing in the block competes with the body.',
        rules: [
          {
            selector: '#nd-page div:has(+ h1), #nd-page div:has(+ h1) a',
            css: ['color: var(--color-fd-muted-foreground) !important;', 'font-weight: 400;'],
          },
          { selector: '#nd-page h1', css: ['font-weight: 500;'] },
        ],
      },
      {
        id: 'i',
        label: 'Rule above the block',
        note: 'A hairline and extra top space separate the header from the nav bar above it, instead of only below the buttons.',
        rules: [
          {
            selector: '#nd-page div:has(+ h1)',
            css: ['border-top: 1px solid var(--color-fd-border);', 'padding-top: 1rem;', 'margin-top: 0.25rem;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Dense header',
        note: 'Smaller title, tighter gaps and borderless buttons for a header that takes up less vertical room.',
        rules: [
          { selector: '#nd-page h1', css: ['font-size: 1.15em;', 'font-weight: 600;'] },
          { selector: '#nd-page div:has(+ h1)', css: ['font-size: 0.75rem;', 'margin-bottom: -0.25rem;'] },
          { selector: '#nd-page h1 + div', css: ['gap: 0.35rem;'] },
          { selector: '#nd-page h1 + div button', css: ['border: none;', 'padding-inline: 0.3rem;'] },
        ],
      },
    ],
  },
  {
    key: 'footer',
    label: 'Prev / next footer',
    why: 'Every page ends with one; today\'s cards repeat two paragraphs of the target page\'s own description under every link.',
    previewId: 'footer',
    variants: [
      { id: 'a', label: 'Bordered cards, no description (today)' },
      {
        id: 'b',
        label: 'Minimal, plain links',
        note: 'No card, no hover fill.',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex)',
            css: ['border: none;', 'padding: 0.25rem 0;', 'background: transparent;'],
          },
          {
            selector: '#nd-page a:has(> div.inline-flex):hover',
            css: ['background: transparent;'],
          },
          {
            selector: '#nd-page a:has(> div.inline-flex) > div.inline-flex',
            css: ['font-weight: 500;', 'color: var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'c',
        label: '"Previous" / "Next" label',
        note: 'The "Next" rule relies on `.text-end` to outweigh the plain `:has()` selector on specificity — both match the same anchor, so the more specific one must win.',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex)::before',
            css: [
              'display: block;',
              "content: 'Previous';",
              'font-size: 0.6875rem;',
              'font-weight: 600;',
              'letter-spacing: 0.05em;',
              'text-transform: uppercase;',
              'color: var(--color-fd-muted-foreground);',
              'margin-bottom: 0.3rem;',
            ],
          },
          {
            selector: '#nd-page a.text-end:has(> div.inline-flex)::before',
            css: ["content: 'Next';", 'text-align: right;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'One row, divided by a hairline',
        note: 'Instead of two boxed cards.',
        rules: [
          {
            selector: '#nd-page div.grid.gap-4:has(> a > div.inline-flex)',
            css: ['display: flex;', 'gap: 0;', 'border-top: 1px solid var(--color-fd-border);', 'padding-top: 0.75rem;'],
          },
          {
            selector: '#nd-page a:has(> div.inline-flex)',
            css: ['border: none;', 'border-radius: 0;', 'flex: 1;', 'background: transparent;'],
          },
          {
            selector: '#nd-page a:has(> div.inline-flex):first-child',
            css: ['border-right: 1px solid var(--color-fd-border);', 'padding-right: 1.25rem;'],
          },
          {
            selector: '#nd-page a.text-end',
            css: ['padding-left: 1.25rem;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Stacked single column',
        note: 'Previous and Next stack as full-width rows instead of sitting side by side in a two-column grid.',
        rules: [
          { selector: '#nd-page div.grid.gap-4:has(> a > div.inline-flex)', css: ['grid-template-columns: 1fr;'] },
        ],
      },
      {
        id: 'f',
        label: 'Filled pill, no border',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex)',
            css: ['border: none;', 'background: var(--color-fd-muted);', 'border-radius: 999px;', 'padding: 0.6rem 1rem;'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Accent arrow icons',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex) svg',
            css: ['color: var(--color-fd-primary);', 'width: 20px;', 'height: 20px;'],
          },
        ],
      },
      {
        id: 'h',
        label: 'Elevated cards, shadow on hover',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex)',
            css: [
              'border-color: transparent;',
              'border-radius: 16px;',
              'box-shadow: 0 2px 10px -4px color-mix(in srgb, var(--color-fd-foreground) 18%, transparent);',
            ],
          },
          {
            selector: '#nd-page a:has(> div.inline-flex):hover',
            css: ['box-shadow: 0 10px 24px -8px color-mix(in srgb, var(--color-fd-foreground) 28%, transparent);'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Dense, compact cards',
        rules: [
          { selector: '#nd-page a:has(> div.inline-flex)', css: ['padding: 0.5rem 0.65rem;', 'gap: 0.25rem;'] },
          { selector: '#nd-page a:has(> div.inline-flex) > div.inline-flex', css: ['font-size: 0.8125rem;'] },
        ],
      },
      {
        id: 'j',
        label: 'Accent top edge, tinted fill',
        rules: [
          {
            selector: '#nd-page a:has(> div.inline-flex)',
            css: [
              'border-top: 3px solid var(--color-fd-primary);',
              'border-radius: 0 0 10px 10px;',
              'background: color-mix(in srgb, var(--color-fd-primary) 5%, var(--color-fd-background));',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'propertymeta',
    label: 'Key metadata strip',
    why: '39 PropertyMeta entries, all on one page (reference/configuration).',
    previewId: 'propertymeta',
    variants: [
      { id: 'a', label: 'Two columns behind a rail (today)' },
      {
        id: 'b',
        label: 'Pills / chips',
        note: 'Wrapping.',
        rules: [
          {
            selector: '.fd-property-meta',
            css: ['display: flex;', 'flex-wrap: wrap;', 'gap: 0.5rem;', 'border-left: none;', 'padding-left: 0;'],
          },
          {
            selector: '.fd-property-meta-item',
            css: [
              'display: inline-flex;',
              'gap: 0.4rem;',
              'align-items: baseline;',
              'border: 1px solid var(--color-fd-border);',
              'background: var(--color-fd-muted);',
              'border-radius: 6px;',
              'padding: 0.15rem 0.55rem;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'One line, hairline-divided',
        rules: [
          {
            selector: '.fd-property-meta',
            css: ['display: flex;', 'flex-wrap: wrap;', 'border-left: none;', 'padding-left: 0;'],
          },
          {
            selector: '.fd-property-meta-item',
            css: [
              'display: inline-flex;',
              'gap: 0.45rem;',
              'align-items: baseline;',
              'padding: 0 0.9rem;',
              'border-left: 1px solid var(--color-fd-border);',
            ],
          },
          {
            selector: '.fd-property-meta-item:first-child',
            css: ['padding-inline-start: 0;', 'border-left: none;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'A sentence',
        rules: [
          {
            selector: '.fd-property-meta',
            css: [
              'display: block;',
              'border-left: none;',
              'padding-left: 0;',
              'color: var(--color-fd-muted-foreground);',
              'font-size: 0.875rem;',
            ],
          },
          { selector: '.fd-property-meta-item', css: ['display: inline;'] },
          {
            selector: ".fd-property-meta-item:not(:last-child)::after",
            css: ["content: ' · ';"],
          },
          {
            selector: '.fd-property-meta-label',
            css: [
              'text-transform: none;',
              'letter-spacing: normal;',
              'font-weight: 400;',
              'font-size: inherit;',
            ],
          },
          {
            selector: '.fd-property-meta-label::after',
            css: ["content: ': ';"],
          },
        ],
      },
      {
        id: 'e',
        label: 'Boxed panel, bolder labels',
        rules: [
          {
            selector: '.fd-property-meta',
            css: ['border: 1px solid var(--color-fd-border);', 'border-radius: 8px;', 'padding: 0.75rem 1rem;'],
          },
          { selector: '.fd-property-meta-label', css: ['font-weight: 800;'] },
        ],
      },
      {
        id: 'f',
        label: 'Accent rail, larger values',
        rules: [
          { selector: '.fd-property-meta', css: ['border-left-color: var(--color-fd-primary);'] },
          { selector: '.fd-property-meta-value', css: ['font-size: 0.95rem;'] },
        ],
      },
      {
        id: 'g',
        label: 'Dense, tightly packed rows',
        rules: [
          { selector: '.fd-property-meta', css: ['gap: 0.05rem 0.6rem;', 'padding-left: 0.5rem;'] },
          { selector: '.fd-property-meta-label', css: ['font-size: 0.625rem;'] },
        ],
      },
      {
        id: 'h',
        label: 'Divider column, right-aligned labels',
        note: 'Labels right-align against a vertical rule instead of sitting flush left of the value.',
        rules: [
          { selector: '.fd-property-meta', css: ['grid-template-columns: 6rem minmax(0, 1fr);'] },
          {
            selector: '.fd-property-meta-label',
            css: ['text-align: end;', 'padding-inline-end: 0.75rem;', 'border-inline-end: 1px solid var(--color-fd-border);'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Card surface, soft shadow',
        rules: [
          {
            selector: '.fd-property-meta',
            css: [
              'border: none;',
              'border-radius: 10px;',
              'padding: 0.85rem 1rem;',
              'background: var(--color-fd-card);',
              'box-shadow: 0 1px 3px color-mix(in srgb, var(--color-fd-foreground) 10%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'j',
        label: 'Mono labels, no rail',
        note: 'The rail disappears and the labels switch to lowercase mono instead of uppercase sans.',
        rules: [
          { selector: '.fd-property-meta', css: ['border-left: none;', 'padding-left: 0;', 'gap: 0.4rem 1.25rem;'] },
          {
            selector: '.fd-property-meta-label',
            css: ['font-family: var(--font-mono, ui-monospace, monospace);', 'text-transform: none;', 'font-weight: 500;'],
          },
        ],
      },
    ],
  },
  {
    key: 'optionlist',
    label: 'Option / argument lists',
    why: '~300 option/arg bullets across 28 command pages — not yet emitted by the docs generator, so these are the heaviest hand-authored markup in the corpus.',
    previewId: 'optionlist',
    variants: [
      { id: 'a', label: 'Default pinned right (today)' },
      {
        id: 'b',
        label: 'Default under the description',
        rules: [
          {
            selector: '.fd-option',
            css: ['display: grid;', 'grid-template-columns: max-content 1fr;', 'column-gap: 0.6rem;', 'row-gap: 0.2rem;'],
          },
          { selector: '.fd-option-head', css: ['display: contents;'] },
          { selector: '.fd-option-flag', css: ['grid-column: 1;', 'grid-row: 1;'] },
          {
            selector: '.fd-option-placeholder,\n.fd-option-required',
            css: ['grid-column: 2;', 'grid-row: 1;'],
          },
          {
            selector: '.fd-option-desc',
            css: ['grid-column: 1 / -1;', 'grid-row: 2;', 'margin-top: 0.3rem;'],
          },
          {
            selector: '.fd-option-default',
            css: [
              'grid-column: 1 / -1;',
              'grid-row: 3;',
              'margin-left: 0;',
              'margin-top: 0.4rem;',
              'width: fit-content;',
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Table-like form',
        note: 'One grid across the whole list, same trick as .fd-property-meta-item uses (display: contents on the wrappers).',
        rules: [
          {
            selector: '.fd-option-list',
            css: [
              'display: grid;',
              'grid-template-columns: minmax(9rem, max-content) minmax(6rem, max-content) minmax(5.5rem, max-content) minmax(0, 1fr);',
              'column-gap: 0.75rem;',
              'border-top: 1px solid var(--color-fd-border);',
            ],
          },
          {
            selector: '.fd-option,\n.fd-option-head',
            css: ['display: contents;'],
          },
          {
            selector:
              '.fd-option-flag,\n.fd-option-placeholder,\n.fd-option-default,\n.fd-option-required,\n.fd-option-desc',
            css: ['padding: 0.55rem 0;', 'border-bottom: 1px solid var(--color-fd-border);'],
          },
          { selector: '.fd-option-flag', css: ['grid-column: 1;'] },
          { selector: '.fd-option-placeholder', css: ['grid-column: 2;'] },
          {
            selector: '.fd-option-default,\n.fd-option-required',
            css: ['grid-column: 3;', 'margin-left: 0;'],
          },
          { selector: '.fd-option-desc', css: ['grid-column: 4;', 'margin-top: 0;'] },
        ],
      },
      {
        id: 'd',
        label: 'Compact, single flowing line',
        note: 'Flag, placeholder, default and description all flow as one wrapped line instead of a head row plus a separate description block.',
        rules: [
          {
            selector: '.fd-option',
            css: [
              'display: flex;',
              'flex-wrap: wrap;',
              'align-items: baseline;',
              'column-gap: 0.5rem;',
              'row-gap: 0.1rem;',
              'padding: 0.35rem 0;',
            ],
          },
          { selector: '.fd-option-head', css: ['display: contents;'] },
          { selector: '.fd-option-default', css: ['margin-left: 0;'] },
          {
            selector: '.fd-option-desc',
            css: ['margin: 0;', 'font-size: 0.8125rem;', 'color: var(--color-fd-muted-foreground);'],
          },
          { selector: '.fd-option-desc p', css: ['display: inline;'] },
        ],
      },
      {
        id: 'e',
        label: 'Boxed card per option',
        rules: [
          { selector: '.fd-option-list', css: ['border-top: none;', 'gap: 0.6rem;'] },
          {
            selector: '.fd-option',
            css: ['border: 1px solid var(--color-fd-border);', 'border-radius: 10px;', 'padding: 0.75rem 0.9rem;'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Accent flag, pill placeholder',
        rules: [
          { selector: '.fd-option-flag', css: ['color: var(--color-fd-primary);'] },
          {
            selector: '.fd-option-placeholder',
            css: ['border: 1px solid var(--color-fd-border);', 'border-radius: 999px;', 'padding: 0.05rem 0.5rem;', 'background: var(--color-fd-muted);'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Dense, zebra-striped rows',
        rules: [
          { selector: '.fd-option', css: ['padding: 0.4rem 0.5rem;', 'border-bottom: none;'] },
          { selector: '.fd-option:nth-child(even)', css: ['background: var(--color-fd-muted);'] },
        ],
      },
      {
        id: 'h',
        label: 'Left accent rail per option',
        rules: [
          { selector: '.fd-option', css: ['border-inline-start: 3px solid var(--color-fd-primary);', 'padding-inline-start: 0.75rem;'] },
        ],
      },
      {
        id: 'i',
        label: 'Numbered option badges',
        note: 'Each option gets a small circled index number instead of relying on list order alone.',
        rules: [
          { selector: '.fd-option-list', css: ['counter-reset: fm-opt;'] },
          { selector: '.fd-option', css: ['position: relative;', 'padding-inline-start: 2.25rem;'] },
          {
            selector: '.fd-option::before',
            css: [
              'counter-increment: fm-opt;',
              'content: counter(fm-opt);',
              'position: absolute;',
              'inset-inline-start: 0;',
              'top: 0.65rem;',
              'width: 1.3rem;',
              'height: 1.3rem;',
              'display: inline-flex;',
              'align-items: center;',
              'justify-content: center;',
              'font-size: 0.65rem;',
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 999px;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'j',
        label: 'Uppercase flag, guided description',
        rules: [
          { selector: '.fd-option-flag', css: ['text-transform: uppercase;', 'letter-spacing: 0.04em;', 'font-weight: 700;'] },
          {
            selector: '.fd-option-desc',
            css: ['border-inline-start: 2px solid var(--color-fd-border);', 'padding-inline-start: 0.75rem;', 'margin-inline-start: 0.1rem;'],
          },
        ],
      },
    ],
  },
  {
    key: 'listmarkers',
    label: 'List markers',
    why: '1,059 bullet points and 78 numbered steps across 65 of 74 pages, 32 of the bullets nested one level — the most repeated structural element after inline code.',
    previewId: 'listmarkers',
    variants: [
      { id: 'a', label: 'Default disc / decimal, same colour as text (today)' },
      {
        id: 'b',
        label: 'Accent-coloured markers, hollow nested bullet',
        note: 'Markers pick up the accent colour; a bullet nested one level switches to an open circle.',
        rules: [
          {
            selector: '.prose ul > li::marker, .prose ol > li::marker',
            css: ['color: var(--color-fd-primary);'],
          },
          { selector: '.prose li ul', css: ['list-style-type: circle;'] },
        ],
      },
      {
        id: 'c',
        label: 'Dash markers, tabular numbers',
        note: 'Bullets become a flat dash instead of a disc; numbered steps get monospace tabular digits so they stay column-aligned.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.25rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2013';",
              'position: absolute;',
              'inset-inline-start: -1.1rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: '.prose ol > li::marker',
            css: [
              'font-variant-numeric: tabular-nums;',
              'font-family: var(--font-mono, ui-monospace, monospace);',
              'font-size: 0.9em;',
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Open-circle bullets, circled step numbers',
        note: 'Numbered lists get a bordered circle around each digit, like the Steps component; bullets become small open circles.',
        rules: [
          {
            selector: '.prose ul > li::marker',
            css: ["content: '\\25CB  ';", 'color: var(--color-fd-muted-foreground);'],
          },
          {
            selector: '.prose ol',
            css: ['list-style: none;', 'padding-inline-start: 0;', 'counter-reset: fm-step;'],
          },
          {
            selector: '.prose ol > li',
            css: ['position: relative;', 'padding-inline-start: 2rem;'],
          },
          {
            selector: '.prose ol > li::before',
            css: [
              'counter-increment: fm-step;',
              'content: counter(fm-step);',
              'position: absolute;',
              'inset-inline-start: 0;',
              'top: 0.05em;',
              'width: 1.4rem;',
              'height: 1.4rem;',
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 999px;',
              'display: inline-flex;',
              'align-items: center;',
              'justify-content: center;',
              'font-size: 0.75em;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Square markers, bold numbers',
        rules: [
          { selector: '.prose ul > li::marker', css: ["content: '\\25AA  ';", 'color: var(--color-fd-muted-foreground);'] },
          { selector: '.prose ol > li::marker', css: ['font-weight: 700;'] },
        ],
      },
      {
        id: 'f',
        label: 'Chevron bullets, muted dash when nested',
        note: 'A nested item repeating its parent\'s marker reads as a sibling; the second level drops to a muted dash so the indent is legible without counting it.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.25rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: ["content: '\\203A';", 'position: absolute;', 'inset-inline-start: -1rem;', 'color: var(--color-fd-primary);', 'font-weight: 700;'],
          },
          {
            selector: '.prose li ul > li::before',
            css: ["content: '\\2013';", 'color: var(--color-fd-muted-foreground);', 'font-weight: 400;'],
          },
          {
            selector: '.prose li li ul > li::before',
            css: ["content: '\\00B7';", 'color: var(--color-fd-muted-foreground);', 'font-weight: 700;'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Hanging numbered steps',
        note: 'The number sits outdented into the margin instead of inside the text column.',
        rules: [
          { selector: '.prose ol', css: ['list-style: none;', 'padding-inline-start: 0;', 'counter-reset: fm-hang;'] },
          { selector: '.prose ol > li', css: ['position: relative;', 'padding-inline-start: 1.75rem;'] },
          {
            selector: '.prose ol > li::before',
            css: [
              'counter-increment: fm-hang;',
              "content: counter(fm-hang) '.';",
              'position: absolute;',
              'inset-inline-start: 0;',
              'font-variant-numeric: tabular-nums;',
              'color: var(--color-fd-muted-foreground);',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Tight spacing',
        rules: [
          { selector: '.prose ul > li,\n.prose ol > li', css: ['margin-block: 0.1rem;'] },
          { selector: '.prose ul,\n.prose ol', css: ['line-height: 1.35;'] },
        ],
      },
      {
        id: 'i',
        label: 'Loose, airy spacing',
        rules: [
          { selector: '.prose ul > li,\n.prose ol > li', css: ['margin-block: 0.65rem;'] },
          { selector: '.prose ul,\n.prose ol', css: ['line-height: 1.75;'] },
        ],
      },
      {
        id: 'j',
        label: 'Nested tree guide-line',
        note: 'A nested list grows a vertical rule connecting it back to its parent item.',
        rules: [
          {
            selector: '.prose li > ul,\n.prose li > ol',
            css: ['border-inline-start: 1px solid var(--color-fd-border);', 'padding-inline-start: 1rem;', 'margin-inline-start: 0.3rem;'],
          },
        ],
      },
      {
        id: 'k',
        label: 'Marker and weight change with depth',
        note: 'Three levels, three markers: filled accent dot, hollow ring, then an en-dash, each a step quieter -- depth is readable from the marker alone, not from the indent.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.25rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -0.95rem;',
              'top: 0.62em;',
              'width: 6px;',
              'height: 6px;',
              'border-radius: 999px;',
              'background: var(--color-fd-primary);',
            ],
          },
          {
            selector: '.prose li ul > li::before',
            css: [
              'background: transparent;',
              'border: 1.5px solid var(--color-fd-muted-foreground);',
              'width: 7px;',
              'height: 7px;',
            ],
          },
          {
            selector: '.prose li li ul > li::before',
            css: [
              "content: '\\2013';",
              'background: none;',
              'border: none;',
              'top: 0;',
              'width: auto;',
              'height: auto;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
      {
        id: 'l',
        label: 'tree(1) connectors on nested items',
        note: 'Nested items get the box-drawing elbows `tree` prints, with the last child closing the run -- the shape an operator already reads in a terminal.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.1rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2022';",
              'position: absolute;',
              'inset-inline-start: -0.9rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          { selector: '.prose li ul', css: ['padding-inline-start: 1.35rem;'] },
          {
            selector: '.prose li ul > li::before',
            css: [
              "content: '\\251C\\2500';",
              'inset-inline-start: -1.35rem;',
              'font-family: ui-monospace, SFMono-Regular, Menlo, monospace;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: '.prose li ul > li:last-child::before',
            css: ["content: '\\2514\\2500';"],
          },
        ],
      },
      {
        id: 'm',
        label: 'Nested items on a quiet rail',
        note: 'A vertical rule down the nested block replaces its markers, so a long sublist reads as one unit instead of nine repeated bullets.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.1rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2022';",
              'position: absolute;',
              'inset-inline-start: -0.9rem;',
              'color: var(--color-fd-primary);',
            ],
          },
          {
            selector: '.prose li ul',
            css: [
              'border-inline-start: 2px solid var(--color-fd-border);',
              'padding-inline-start: 0.85rem;',
              'margin-inline-start: 0.1rem;',
            ],
          },
          { selector: '.prose li ul > li::before', css: ['content: none;'] },
        ],
      },
      {
        id: 'n',
        label: 'tree(1) connectors on a dotted spine',
        note: 'Like l, but the gap between siblings is carried by a dotted vertical rule, the way tree(1) continues a run -- the branch reads as one block rather than three detached elbows.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.1rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2022';",
              'position: absolute;',
              'inset-inline-start: -0.9rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: '.prose li ul',
            css: [
              'position: relative;',
              'padding-inline-start: 1.35rem;',
              'border-inline-start: 1px dotted var(--color-fd-muted-foreground);',
              'margin-inline-start: 0.15rem;',
            ],
          },
          {
            selector: '.prose li ul > li::before',
            css: [
              "content: '\\2500';",
              'inset-inline-start: -1.2rem;',
              'font-family: ui-monospace, SFMono-Regular, Menlo, monospace;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            // The spine is drawn by the <ul>, so the last child masks the tail
            // below its own elbow instead of the elbow drawing it.
            selector: '.prose li ul > li:last-child::after',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -1.36rem;',
              'top: 0.95em;',
              'bottom: -0.5rem;',
              'width: 3px;',
              'background: var(--color-fd-background);',
            ],
          },
        ],
      },
      {
        id: 'o',
        label: 'tree(1) elbows with a dotted spine',
        note: 'l\'s full elbows, kept, with n\'s dotted vertical carrying the gap between them -- the elbow marks the item, the spine marks the run.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.1rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2022';",
              'position: absolute;',
              'inset-inline-start: -0.9rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          {
            selector: '.prose li ul',
            css: [
              'position: relative;',
              'padding-inline-start: 1.35rem;',
              'border-inline-start: 1px dotted var(--color-fd-muted-foreground);',
              'margin-inline-start: 0.15rem;',
            ],
          },
          {
            selector: '.prose li ul > li::before',
            css: [
              "content: '\\251C\\2500';",
              'inset-inline-start: -1.36rem;',
              'font-family: ui-monospace, SFMono-Regular, Menlo, monospace;',
              'color: var(--color-fd-muted-foreground);',
              'background: var(--color-fd-background);',
            ],
          },
          {
            selector: '.prose li ul > li:last-child::before',
            css: ["content: '\\2514\\2500';"],
          },
          {
            // The spine belongs to the <ul>, so it would run past the closing
            // elbow; the last child paints over the leftover tail.
            selector: '.prose li ul > li:last-child::after',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -1.36rem;',
              'top: 0.95em;',
              'bottom: -0.6rem;',
              'width: 3px;',
              'background: var(--color-fd-background);',
            ],
          },
        ],
      },
      {
        id: 'p',
        label: 'tree(1) branches, drawn as rules',
        note: 'The same shape as o without the box-drawing glyphs: each item draws its own vertical and elbow as borders, so the line is continuous, lands exactly on the text baseline, and the last item simply stops -- nothing is masked.',
        rules: [
          { selector: '.prose ul', css: ['list-style: none;', 'padding-inline-start: 1.1rem;'] },
          { selector: '.prose ul > li', css: ['position: relative;'] },
          {
            selector: '.prose ul > li::before',
            css: [
              "content: '\\2022';",
              'position: absolute;',
              'inset-inline-start: -0.9rem;',
              'color: var(--color-fd-muted-foreground);',
            ],
          },
          { selector: '.prose li ul', css: ['padding-inline-start: 1.4rem;', 'margin-inline-start: 0.15rem;'] },
          {
            // Vertical: full height for a middle child, cut at the elbow for the
            // last one, which is what ends the run without anything painting over it.
            selector: '.prose li ul > li::before',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -1rem;',
              'top: 0;',
              'bottom: 0;',
              'width: 0;',
              'border-inline-start: 1px dotted var(--color-fd-muted-foreground);',
              'color: transparent;',
            ],
          },
          {
            selector: '.prose li ul > li:last-child::before',
            css: ['bottom: auto;', 'height: 0.85em;'],
          },
          {
            selector: '.prose li ul > li::after',
            css: [
              "content: '';",
              'position: absolute;',
              'inset-inline-start: -1rem;',
              'top: 0.85em;',
              'width: 0.7rem;',
              'border-top: 1px dotted var(--color-fd-muted-foreground);',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'hr',
    label: 'Horizontal rules',
    why: '100 real dividers across 14 pages; 76 of those sit on the 6 reference pages, and reference/configuration alone carries 47 of them.',
    previewId: 'hr',
    variants: [
      { id: 'a', label: 'Short 2.5rem tick (today)' },
      {
        id: 'b',
        label: 'Full-width hairline',
        note: 'A classic plain divider spanning the whole column, 1px instead of 2.',
        rules: [
          { selector: '.prose hr', css: ['width: 100%;', 'border-top: 1px solid var(--color-fd-border);'] },
        ],
      },
      {
        id: 'c',
        label: 'Centered dot divider',
        note: 'No line at all — a single muted dot marks the break, like a printed section mark.',
        rules: [
          {
            selector: '.prose hr',
            css: ['width: 100%;', 'border: none;', 'text-align: center;', 'height: 1.2rem;'],
          },
          {
            selector: '.prose hr::after',
            css: ["content: '\\2022';", 'color: var(--color-fd-muted-foreground);', 'font-size: 1.2rem;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Dashed, full-width, tighter margin',
        note: 'Denser separation for pages like reference/configuration, where 47 entries sit back to back.',
        rules: [
          {
            selector: '.prose hr',
            css: [
              'width: 100%;',
              'border: none;',
              'border-top: 1px dashed var(--color-fd-border);',
              'margin: 1.25rem 0 1.5rem;',
            ],
          },
        ],
      },
      {
        id: 'e',
        label: 'Inset, centered short rule',
        rules: [
          { selector: '.prose hr', css: ['width: 60%;', 'margin-inline: auto;', 'border: none;', 'border-top: 1px solid var(--color-fd-border);', 'margin-block: 2rem;'] },
        ],
      },
      {
        id: 'f',
        label: 'Gradient fade divider',
        rules: [
          {
            selector: '.prose hr',
            css: ['width: 100%;', 'height: 1px;', 'border: none;', 'background: linear-gradient(to right, transparent, var(--color-fd-border) 20%, var(--color-fd-border) 80%, transparent);'],
          },
        ],
      },
      {
        id: 'g',
        label: 'Glyph divider',
        note: 'No line — a small centred glyph marks the break, like a printed section ornament.',
        rules: [
          { selector: '.prose hr', css: ['width: 100%;', 'border: none;', 'text-align: center;', 'height: 1.4rem;'] },
          {
            selector: '.prose hr::after',
            css: ["content: '\\2042';", 'color: var(--color-fd-muted-foreground);', 'font-size: 1rem;', 'letter-spacing: 0.3em;'],
          },
        ],
      },
      {
        id: 'h',
        label: 'Invisible, spacing only',
        note: 'No visible mark at all — the break is carried entirely by a wider vertical gap.',
        rules: [{ selector: '.prose hr', css: ['border: none;', 'height: 0;', 'margin: 3rem 0;'] }],
      },
      {
        id: 'i',
        label: 'Double hairline',
        rules: [
          {
            selector: '.prose hr',
            css: ['width: 100%;', 'border: none;', 'border-top: 1px solid var(--color-fd-border);', 'box-shadow: 0 4px 0 0 var(--color-fd-border);', 'margin-block: 1.75rem;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Thick short bar, extra space',
        rules: [
          { selector: '.prose hr', css: ['border: none;', 'border-top: 4px solid var(--color-fd-border);', 'margin: 3.5rem 0;'] },
        ],
      },
    ],
  },
  {
    key: 'search',
    label: 'Search dialog',
    why: 'One shared ⌘K dialog sits behind the trigger on all 74 pages — the one piece of chrome a reader touches before reading anything.',
    previewId: 'search',
    variants: [
      { id: 'a', label: 'Bordered chip trigger, flat fill on the active result (today)' },
      {
        id: 'b',
        label: 'Accent-tinted trigger, accent bar on the active result',
        note: 'The trigger reads as a call to action; a result no longer fills with colour, it gets a left bar instead.',
        rules: [
          {
            selector: '[data-search-full], [data-search]',
            css: [
              'background: var(--rt-accent-bg) !important;',
              'border-color: color-mix(in srgb, var(--color-fd-primary) 40%, transparent) !important;',
              'color: var(--color-fd-primary) !important;',
            ],
          },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: transparent !important;', 'border-inline-start: 2px solid var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Ghost trigger, squared dialog, bold active text',
        note: 'The trigger drops its border; the dialog loses its rounding and the active result is marked by weight, not fill.',
        rules: [
          {
            selector: '[data-search-full]',
            css: ['background: transparent !important;', 'border-color: transparent !important;'],
          },
          { selector: '#fd-search-dialog-content', css: ['border-radius: 4px !important;'] },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: transparent !important;', 'font-weight: 700;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Accent icon, tighter rows, underline on active',
        note: 'The search icon alone carries the accent; results pack tighter and the active row gets an underline instead of a fill.',
        rules: [
          { selector: '[data-search-full] svg, [data-search] svg', css: ['color: var(--color-fd-primary);'] },
          { selector: "#fd-search-list [role='option']", css: ['padding-block: 0.35rem !important;'] },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: transparent !important;', 'box-shadow: inset 0 -2px 0 0 var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Pill-shaped trigger',
        note: 'The dialog corners round further to match, and the active result becomes a full pill instead of a rounded box.',
        rules: [
          { selector: '[data-search-full]', css: ['border-radius: 999px;', 'padding-inline: 1rem;'] },
          { selector: '[data-search]', css: ['border-radius: 999px;'] },
          { selector: '#fd-search-dialog-content', css: ['border-radius: 28px !important;'] },
          { selector: "#fd-search-list [role='option'][aria-selected='true']", css: ['border-radius: 999px !important;'] },
        ],
      },
      {
        id: 'f',
        label: 'Compact trigger, no shortcut hint',
        note: 'The dialog trims to match: a tighter header row and denser result rows throughout.',
        rules: [
          { selector: '[data-search-full]', css: ['border-radius: 999px;', 'padding: 0.4rem 0.6rem;', 'gap: 0.35rem;'] },
          { selector: '[data-search-full] > div:last-child', css: ['display: none;'] },
          { selector: '#fd-search-dialog-content > div:first-child', css: ['padding: 0.3rem 0.5rem !important;'] },
          { selector: "#fd-search-list [role='option']", css: ['padding-block: 0.25rem !important;'] },
        ],
      },
      {
        id: 'g',
        label: 'Frosted glass dialog',
        rules: [
          {
            selector: '#fd-search-dialog-content',
            css: [
              'border-radius: 20px !important;',
              'backdrop-filter: blur(12px);',
              'background: color-mix(in srgb, var(--color-fd-popover) 85%, transparent) !important;',
              'box-shadow: 0 20px 50px -12px color-mix(in srgb, var(--color-fd-foreground) 30%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Divided result rows',
        note: 'Results get a hairline between rows instead of a rounded fill; the active row is marked by colour, not background.',
        rules: [
          { selector: "#fd-search-list [role='option']", css: ['border-radius: 0;', 'border-bottom: 1px solid var(--color-fd-border);'] },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: transparent !important;', 'color: var(--color-fd-primary);'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Inset ring on the active row',
        rules: [
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: transparent !important;', 'box-shadow: inset 0 0 0 1.5px var(--color-fd-primary);', 'border-radius: 8px;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Flat ghost trigger, dense header',
        rules: [
          { selector: '[data-search-full]', css: ['background: transparent !important;', 'border: none !important;', 'padding-inline: 0.25rem;'] },
          { selector: '#fd-search-dialog-content > div:first-child', css: ['padding: 0.5rem 0.75rem !important;'] },
        ],
      },
      {
        id: 'k',
        label: 'Elevated dialog, card-per-result',
        note: 'The dialog drops its border for a deep soft shadow instead; each result becomes its own bordered card rather than a row in a shared list.',
        rules: [
          {
            selector: '#fd-search-dialog-content',
            css: [
              'border-color: transparent !important;',
              'border-radius: 16px !important;',
              'box-shadow: 0 32px 64px -20px color-mix(in srgb, var(--color-fd-foreground) 35%, transparent) !important;',
            ],
          },
          {
            selector: "#fd-search-list [role='option']",
            css: [
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 10px;',
              'margin-block-end: 0.4rem;',
              'box-shadow: 0 1px 2px color-mix(in srgb, var(--color-fd-foreground) 8%, transparent);',
            ],
          },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: [
              'border-color: var(--color-fd-primary);',
              'box-shadow: 0 4px 10px color-mix(in srgb, var(--color-fd-primary) 25%, transparent);',
            ],
          },
        ],
      },
      {
        id: 'l',
        label: 'Boxed input, ruled header',
        note: 'The search field gets its own bordered box instead of sitting bare in the header row, and a bolder rule separates the header from results.',
        rules: [
          {
            selector: '[data-fd-search-dialog-input]',
            css: [
              'background: var(--color-fd-background) !important;',
              'border: 1px solid var(--color-fd-border);',
              'border-radius: 8px;',
              'padding: 0.4rem 0.6rem;',
            ],
          },
          {
            selector: '#fd-search-dialog-content > div:first-child',
            css: ['border-bottom: 2px solid var(--color-fd-border) !important;', 'padding-block: 1rem !important;'],
          },
        ],
      },
      {
        id: 'm',
        label: 'Striped, flush result rows',
        note: 'Rows lose their rounding and sit flush edge to edge; even rows get a faint tint instead, and the active row becomes a solid accent fill.',
        rules: [
          { selector: "#fd-search-list [role='option']", css: ['border-radius: 0 !important;'] },
          { selector: "#fd-search-list [role='option']:nth-child(even)", css: ['background: var(--color-fd-muted) !important;'] },
          {
            selector: "#fd-search-list [role='option'][aria-selected='true']",
            css: ['background: var(--color-fd-primary) !important;', 'color: var(--color-fd-primary-foreground) !important;'],
          },
        ],
      },
      {
        id: 'n',
        label: 'Breadcrumb-led results',
        note: 'The section breadcrumb goes bold and accented above each result; the result title itself drops to a plain, unemphasised weight.',
        rules: [
          {
            selector: "#fd-search-list [role='option'] > div.text-xs",
            css: ['text-transform: uppercase;', 'letter-spacing: 0.05em;', 'font-weight: 700;', 'color: var(--color-fd-primary) !important;'],
          },
          {
            selector: "#fd-search-list [role='option'] .prose.font-medium",
            css: ['font-weight: 400 !important;', 'color: var(--color-fd-muted-foreground) !important;'],
          },
        ],
      },
      {
        id: 'o',
        label: 'Framed empty state',
        note: 'A query with no matches gets a dashed accent-coloured frame instead of a line of plain muted text.',
        rules: [
          {
            selector: "#fd-search-list [role='status']",
            css: [
              'padding: 2rem 1rem !important;',
              'margin: 0.5rem;',
              'border: 1px dashed var(--color-fd-primary);',
              'border-radius: 12px;',
              'color: var(--color-fd-primary) !important;',
              'font-weight: 600;',
            ],
          },
        ],
      },
      {
        id: 'p',
        label: 'Keyboard-hint footer',
        note: 'A ruled footer row of keyboard hints appears under the results, generated purely in CSS since the dialog ships none today.',
        rules: [
          {
            selector: '#fd-search-dialog-content::after',
            css: [
              "content: '\u2191\u2193 navigate \u00b7 \u21b5 open \u00b7 esc close';",
              'display: block;',
              'padding: 0.5rem 0.75rem;',
              'border-top: 1px solid var(--color-fd-border);',
              'font-size: 0.75rem;',
              'color: var(--color-fd-muted-foreground);',
              'text-align: center;',
            ],
          },
        ],
      },
    ],
  },
  {
    key: 'mermaid',
    label: 'Mermaid diagram panel',
    why: '8 diagrams on 5 pages, 4 of them in deploy/pipeline alone — few in number, each one a full-width focal panel no other entry touches.',
    previewId: 'mermaid',
    variants: [
      { id: 'a', label: 'Card surface, border, rounded-lg (today)' },
      {
        id: 'b',
        label: 'Flat, tinted, no border',
        note: 'Blends into the page instead of sitting on its own surface.',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['background: var(--color-fd-muted) !important;', 'border: none;', 'border-radius: 0;'],
          },
        ],
      },
      {
        id: 'c',
        label: 'Framed, accent top bar, sharp corners',
        note: 'A coloured top edge marks it as a diagram before the content loads.',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['border-radius: 0;', 'border-top: 3px solid var(--color-fd-primary);', 'padding-top: 1.25rem;'],
          },
        ],
      },
      {
        id: 'd',
        label: 'Dashed "sketch" panel, bigger radius',
        note: 'A dashed border suggests a diagram, not a content card; more padding gives it room to breathe.',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['border-style: dashed;', 'border-radius: 16px;', 'padding: 1.5rem;'],
          },
        ],
      },
      {
        id: 'e',
        label: 'Flush, edge-to-edge',
        note: 'No card, no border, no padding — the diagram bleeds into the page instead of sitting on its own surface.',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['background: transparent !important;', 'border: none;', 'border-radius: 0;', 'padding: 0;'],
          },
        ],
      },
      {
        id: 'f',
        label: 'Extra caption space below',
        rules: [
          { selector: '.prose .not-prose.bg-fd-card.rounded-lg.border', css: ['padding-bottom: 2.5rem;', 'margin-bottom: 1.75rem;'] },
        ],
      },
      {
        id: 'g',
        label: 'Tinted, floating panel',
        note: 'No border; a soft shadow lifts the panel instead, with a faint accent tint behind the diagram.',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: [
              'border: none;',
              'background: color-mix(in srgb, var(--color-fd-primary) 4%, var(--color-fd-card));',
              'box-shadow: 0 8px 24px -10px color-mix(in srgb, var(--color-fd-foreground) 22%, transparent);',
              'padding: 1.75rem;',
            ],
          },
        ],
      },
      {
        id: 'h',
        label: 'Double-line frame',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['border-radius: 6px;', 'box-shadow: 0 0 0 1px var(--color-fd-background), 0 0 0 3px var(--color-fd-border);'],
          },
        ],
      },
      {
        id: 'i',
        label: 'Accent left bar, sharp corners',
        rules: [
          {
            selector: '.prose .not-prose.bg-fd-card.rounded-lg.border',
            css: ['border: none;', 'border-inline-start: 4px solid var(--color-fd-primary);', 'border-radius: 0;', 'padding-inline-start: 1.25rem;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Compact, dense panel',
        rules: [
          { selector: '.prose .not-prose.bg-fd-card.rounded-lg.border', css: ['padding: 0.6rem;', 'border-radius: 6px;'] },
        ],
      },
    ],
  },
];

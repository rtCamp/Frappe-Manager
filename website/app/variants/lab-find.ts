// TEMPORARY — "show me one of these" for the theme lab drawer. Dev-only;
// scripts/build.mjs keeps all of app/variants/ out of website/out.
//
// Two facts per element: how to FIND a live instance in the rendered DOM, and
// one page that is known to carry several, for when the page you are on has
// none. The pages come from the corpus counts measured over
// website/content/docs/**/*.mdx, so each one genuinely has the element.
'use client';

export interface FindTarget {
  /** Matches real instances on whatever page is open. */
  selector: string;
  /** Pages known to carry this element, walked in order once the instances on
   *  the current page run out. Taken from grepping website/content/docs, so
   *  every entry genuinely has one. */
  pages: string[];
}

export const FIND: Record<string, FindTarget> = {
  font: {
    selector: '#nd-page p',
    pages: ['/reference/configuration', '/faq', '/deploy/pipeline', '/server/hosting'],
  },
  code: {
    selector: '#nd-page p code, #nd-page li code',
    pages: ['/reference/configuration', '/commands/create', '/faq', '/deploy/pipeline'],
  },
  codeblock: {
    selector: '#nd-page figure.shiki',
    pages: ['/getting-started/quick-start', '/server/hosting', '/deploy/bake', '/reference/scripting'],
  },
  table: {
    selector: '#nd-page table',
    pages: ['/deploy/pipeline', '/deploy/index', '/concepts/runtimes', '/getting-started/installation'],
  },
  callout: {
    selector: '#nd-page div[style*="--callout-color"]',
    pages: ['/faq', '/reference/configuration', '/server/hosting', '/deploy/bake'],
  },
  heading: {
    selector: '#nd-page h2, #nd-page h3',
    pages: ['/reference/configuration', '/faq', '/deploy/pipeline', '/server/hosting'],
  },
  toc: {
    selector: '#nd-toc',
    pages: ['/deploy/pipeline', '/reference/configuration', '/faq', '/server/hosting'],
  },
  cards: {
    selector: '#nd-page [data-card="true"]',
    pages: ['/', '/getting-started/index', '/deploy/index', '/deploy/pipeline'],
  },
  propertymeta: { selector: '#nd-page .fd-property-meta', pages: ['/reference/configuration'] },
  // `<OptionList>` is built and registered but no page uses it yet: it arrives
  // with the CLI-docs generator rewrite, so the lab can offer its variants but
  // has no live instance to show. Measured: zero occurrences across
  // website/content/docs/**/*.mdx; only /demo-shapes renders one.
  optionlist: { selector: '#nd-page .fd-option-list', pages: [] },
  // The `footer` element styles the prev/next page nav that ends every page,
  // not the unused `.fd-property-footer` component -- see elements/chrome.ts.
  footer: {
    selector: '#nd-page a:has(> div.inline-flex)',
    pages: ['/reference/configuration', '/deploy/pipeline', '/faq'],
  },
  steps: {
    selector: '#nd-page .fd-steps',
    pages: ['/server/hosting', '/server/https/ssl-dns', '/deploy/index'],
  },
  links: {
    selector: '#nd-page p a:not([data-card])',
    pages: ['/faq', '/deploy/index', '/reference/configuration', '/server/hosting'],
  },
  sidebar: {
    selector: '#nd-sidebar',
    pages: ['/commands/create', '/reference/configuration', '/server/hosting', '/'],
  },
  pageheader: {
    selector: '#nd-page h1',
    pages: ['/server/https/ssl', '/reference/configuration', '/changelog', '/'],
  },
  blockquote: { selector: '#nd-page blockquote', pages: ['/changelog'] },
  listmarkers: {
    selector: '#nd-page ul > li, #nd-page ol > li',
    pages: ['/faq', '/reference/configuration', '/server/hosting', '/concepts/runtimes'],
  },
  search: {
    selector: '#nd-docs-search-trigger, button[data-search-full]',
    pages: ['/', '/faq', '/reference/configuration'],
  },
  diagram: {
    selector: '#nd-page svg[id^="mermaid-"] .node',
    pages: ['/deploy/pipeline', '/reference/architecture', '/deploy/bake', '/deploy/transports'],
  },
  mermaid: {
    // The diagram renders client-side into an svg whose id mermaid generates;
    // the wrapper carries no stable class, so the svg id is the only anchor.
    selector: '#nd-page svg[id^="mermaid-"]',
    pages: ['/deploy/pipeline', '/deploy/index', '/deploy/transports', '/reference/architecture'],
  },
  hr: {
    selector: '#nd-page hr',
    pages: ['/reference/configuration', '/deploy/pipeline', '/deploy/index', '/commands/create'],
  },
};

/** Visible matches only: a selector can hit elements inside a collapsed
 *  <details> or an inactive tab, and scrolling to one of those looks broken. */
/** Page paths in FIND are route paths; `usePathname()` includes the basePath
 *  and a trailing slash, so comparisons have to normalise both. */
export function routePath(pathname: string): string {
  const base = process.env.NEXT_PUBLIC_BASE_PATH ?? '';
  const stripped = base && pathname.startsWith(base) ? pathname.slice(base.length) : pathname;
  const trimmed = stripped.replace(/\/$/, '');
  return trimmed === '' ? '/' : trimmed;
}

export function visibleMatches(selector: string): HTMLElement[] {
  const all = Array.from(document.querySelectorAll<HTMLElement>(selector));
  return all.filter((el) => el.getClientRects().length > 0);
}

export function flash(el: HTMLElement): void {
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });

  // `outline` is not painted on SVG content, so a mermaid node highlighted that
  // way looks like nothing happened. A drop-shadow filter is the one highlight
  // both HTML and SVG honour.
  if (el instanceof SVGElement) {
    const previous = el.style.filter;
    el.style.filter = 'drop-shadow(0 0 0 var(--color-fd-primary)) drop-shadow(0 0 6px var(--color-fd-primary))';
    setTimeout(() => {
      el.style.filter = previous;
    }, 1600);
    return;
  }

  const previous = el.style.outline;
  el.style.outline = '2px solid var(--color-fd-primary)';
  el.style.outlineOffset = '3px';
  setTimeout(() => {
    el.style.outline = previous;
    el.style.outlineOffset = '';
  }, 1600);
}

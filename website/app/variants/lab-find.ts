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
    pages: ['/lookup/configuration', '/troubleshoot', '/understand/deploy-pipeline', '/tasks/build-an-image'],
  },
  code: {
    selector: '#nd-page p code, #nd-page li code',
    pages: ['/lookup/configuration', '/lookup/commands/create', '/troubleshoot', '/understand/deploy-pipeline'],
  },
  codeblock: {
    selector: '#nd-page figure.shiki',
    pages: ['/start/install-fmx', '/tasks/build-an-image', '/lookup/scripting', '/tasks/browsing-a-sites-database'],
  },
  table: {
    selector: '#nd-page table',
    pages: ['/understand/environments', '/understand/runtimes', '/understand', '/tasks/attach-an-external-database'],
  },
  callout: {
    selector: '#nd-page div[style*="--callout-color"]',
    pages: ['/lookup/backups', '/lookup/configuration/bench-basics', '/lookup/migrations', '/tasks/back-up-and-restore-site-data'],
  },
  heading: {
    selector: '#nd-page h2, #nd-page h3',
    pages: ['/lookup/configuration', '/troubleshoot', '/understand/deploy-pipeline', '/tasks/build-an-image'],
  },
  toc: {
    selector: '#nd-toc',
    pages: ['/understand/deploy-pipeline', '/lookup/configuration', '/troubleshoot', '/tasks/build-an-image'],
  },
  cards: {
    selector: '#nd-page [data-card="true"]',
    pages: ['/', '/start', '/lookup', '/tasks/build-an-image'],
  },
  propertymeta: { selector: '#nd-page .fd-property-meta', pages: ['/lookup/configuration/bench-basics'] },
  // `<OptionList>` is built and registered but no page uses it yet: it arrives
  // with the CLI-docs generator rewrite, so the lab can offer its variants but
  // has no live instance to show. Measured: zero occurrences across
  // website/content/docs/**/*.mdx; only /demo-shapes renders one.
  optionlist: { selector: '#nd-page .fd-option-list', pages: [] },
  // The `footer` element styles the prev/next page nav that ends every page,
  // not the unused `.fd-property-footer` component -- see elements/chrome.ts.
  footer: {
    selector: '#nd-page a:has(> div.inline-flex)',
    pages: ['/lookup/configuration/bench-basics', '/understand/deploy-pipeline', '/troubleshoot'],
  },
  steps: {
    selector: '#nd-page .fd-steps',
    pages: ['/start/install-fmx', '/start/first-bench', '/start/deploy-to-a-server'],
  },
  links: {
    selector: '#nd-page p a:not([data-card])',
    pages: ['/troubleshoot', '/lookup/faq', '/understand/draining-and-pausing-jobs', '/lookup/configuration/bench-basics'],
  },
  sidebar: {
    selector: '#nd-sidebar',
    pages: ['/lookup/commands/create', '/lookup/configuration', '/troubleshoot', '/'],
  },
  pageheader: {
    selector: '#nd-page h1',
    pages: ['/lookup/configuration/security', '/changelog', '/', '/troubleshoot'],
  },
  blockquote: { selector: '#nd-page blockquote', pages: ['/changelog'] },
  listmarkers: {
    selector: '#nd-page ul > li, #nd-page ol > li',
    pages: ['/troubleshoot', '/lookup/configuration', '/understand/runtimes', '/tasks/build-an-image'],
  },
  search: {
    selector: '#nd-docs-search-trigger, button[data-search-full]',
    pages: ['/', '/troubleshoot', '/lookup/configuration'],
  },
  diagram: {
    selector: '#nd-page svg[id^="mermaid-"] .node',
    pages: ['/understand/architecture', '/understand/bake-pipeline', '/understand/deploy-pipeline', '/tasks/move-an-image-to-another-host'],
  },
  mermaid: {
    // The diagram renders client-side into an svg whose id mermaid generates;
    // the wrapper carries no stable class, so the svg id is the only anchor.
    selector: '#nd-page svg[id^="mermaid-"]',
    pages: ['/understand/deploy-pipeline', '/understand/architecture', '/tasks/move-an-image-to-another-host', '/understand/bake-pipeline'],
  },
  hr: {
    selector: '#nd-page hr',
    pages: ['/tasks/attach-an-external-database', '/tasks/back-up-and-restore-site-data', '/tasks/customize-bench-nginx'],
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

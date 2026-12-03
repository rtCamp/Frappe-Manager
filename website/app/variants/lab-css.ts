// Pure function, no JSX: turns ELEMENTS (config.ts) into the attribute-gated
// theme-lab.css stylesheet. Used by generate-css.ts (writes the checked-in
// file developers get from `bun run lab:css`) and could equally be called
// at request time — it has no side effects of its own.

import type { ElementConfig } from './config';

const HEADER = `/* =============================================================================
 * GENERATED — do not hand-edit. Run \`bun run lab:css\` from website/ after
 * changing app/variants/config.ts to refresh this file.
 *
 * Every rule here is gated behind a \`data-v-<element>="<b|c|d>"\` attribute on
 * <html>, set by the picker at /variants/ and restored pre-paint by the
 * inline script in app/layout.tsx. Variant "a" is today's look and needs NO
 * rule here — it is whatever app/global.css already does unconditionally.
 *
 * This whole file (and the \`@import\` of it in app/global.css, and the
 * restore script in app/layout.tsx) is stripped out of production builds by
 * scripts/build.mjs — see that file for how \`bun run build\` guarantees none
 * of this reaches website/out.
 * ========================================================================== */
`;

/** Splits a (possibly comma-joined) selector into its branches and prefixes
 *  each branch with the element's data-v attribute + variant id. */
function prefixSelector(key: string, variantId: string, selector: string): string {
  return selector
    .split(',')
    .map((branch) => `html[data-v-${key}='${variantId}'] ${branch.trim()}`)
    .join(',\n');
}

/** Fumadocs gives every HEADING's text an <a> carrying a VALUELESS `data-card`,
 *  while real <Card> links carry `data-card="true"`. A link rule excluding only
 *  the ="true" form therefore repaints all 296 h2s and 274 h3s as body links.
 *  Two agents have shipped that exact selector, so the generator refuses it
 *  rather than relying on anyone remembering. */
function assertLinkSelectorSafe(key: string, variantId: string, selector: string): void {
  for (const branch of selector.split(',')) {
    const s = branch.trim();
    // Only .prose anchors can collide with heading links; TOC and sidebar anchors live outside it.
    if (!/\.prose\s+a(?![\w-])/.test(s)) continue;
    if (s.includes(":not([data-card])")) continue;
    throw new Error(
      `${key}/${variantId}: selector \`${s}\` styles anchors without \`:not([data-card])\`.\n` +
        `  a[data-card]        -> a HEADING's text (must stay unstyled)\n` +
        `  a[data-card="true"] -> a real Card (styled by the cards element)\n` +
        `Excluding only ="true" leaves every heading coloured and underlined as a link.`,
    );
  }
}

function renderRule(selector: string, css: string[]): string {
  const body = css.map((line) => `  ${line}`).join('\n');
  return `${selector} {\n${body}\n}`;
}

export function buildLabCss(elements: ElementConfig[]): string {
  const sections: string[] = [HEADER];

  elements.forEach((el, i) => {
    const blocks: string[] = [];
    for (const variant of el.variants) {
      if (!variant.rules || variant.rules.length === 0) continue; // "a" (today)
      for (const rule of variant.rules) {
        assertLinkSelectorSafe(el.key, variant.id, rule.selector);
        blocks.push(renderRule(prefixSelector(el.key, variant.id, rule.selector), rule.css));
      }
    }
    if (blocks.length === 0) return;

    const heading = `/* ${'-'.repeat(77)}\n * ${i + 1}. ${el.label} — ${el.why}\n * ${'-'.repeat(75)} */`;
    sections.push(`${heading}\n\n${blocks.join('\n\n')}`);
  });

  return sections.join('\n\n') + '\n';
}

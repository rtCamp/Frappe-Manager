// Single source of truth for the theme lab. Pure data — no JSX, no React
// import — so the lab stylesheet generator and the bake script (both plain
// Bun/Node scripts) can import this module directly with no JSX runtime.
//
// Add a variant: push an object into the right element's `variants` array.
// Add an element: push an object into `ELEMENTS`. Nothing else needs to
// change -- the drawer (lab-panel.tsx), the lab stylesheet (lab-css.ts /
// theme-lab.css) and the bake script (../../scripts/bake-variants.ts) all
// derive from this file alone.
//
// Variant "a" is always "what the site does today" and carries no `rules` —
// it is whatever app/global.css already does unconditionally.

/** Variant ids are single letters from this alphabet, in order; `a` is always
 *  today's look. The list, not a union of literals, is what every consumer
 *  validates against, so adding a letter is a one-line change here. */
export const VARIANT_IDS = ['a','b','c','d','e','f','g','h','i','j','k','l','m','n','o','p'] as const;

import { FONT_ELEMENTS } from './elements/font';
import { TEXT_ELEMENTS } from './elements/text';
import { BLOCKS_ELEMENTS } from './elements/blocks';
import { CHROME_ELEMENTS } from './elements/chrome';
import { DIAGRAM_ELEMENTS } from './elements/diagram';

export type VariantId = (typeof VARIANT_IDS)[number];

export function isVariantId(value: string | null | undefined): value is VariantId {
  return !!value && (VARIANT_IDS as readonly string[]).includes(value);
}

export interface VariantRule {
  /** Selector(s) relative to the real page, exactly as they'd read in plain
   *  global.css (commas allowed). The lab stylesheet prefixes every
   *  comma-branch with `html[data-v-<key>="<id>"]`; the bake script emits
   *  this selector bare, unchanged. */
  selector: string;
  /** Declaration lines, one per entry, no braces, no leading/trailing
   *  whitespace — both generators add their own indentation. */
  css: string[];
}

export interface Variant {
  id: VariantId;
  /** Short name shown next to the radio button in the picker. */
  label: string;
  /** Optional elaboration, shown under the label, for variants whose
   *  behaviour isn't obvious from the label alone. */
  note?: string;
  /** Omitted (or empty) for variant "a" — today's look needs no override. */
  rules?: VariantRule[];
}

export interface ElementConfig {
  /** Becomes the `data-v-<key>` attribute and the picks-summary key. */
  key: string;
  /** Row heading in the picker. */
  label: string;
  /** One-line "why it matters", built from the measured corpus counts. */
  why: string;
  /** Groups elements that share a sample; kept for the bake script's output
   *  comments and for grouping rows that style the same thing. */
  previewId: string;
  variants: Variant[];
}

export const ELEMENTS: ElementConfig[] = [
  ...FONT_ELEMENTS,
  ...TEXT_ELEMENTS,
  ...BLOCKS_ELEMENTS,
  ...CHROME_ELEMENTS,
  ...DIAGRAM_ELEMENTS,
];

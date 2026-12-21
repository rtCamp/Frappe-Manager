// TEMPORARY — shared state for the theme lab (the /variants page and the
// floating panel). Dev-only: scripts/build.mjs keeps all of app/variants/ out
// of website/out. See that script.
'use client';

import { ELEMENTS } from './config';
import { isVariantId } from './config';
import type { VariantId } from './config';

// Same key the pre-paint restore script in app/layout.tsx reads, so a pick
// survives navigation without flashing the default variant first.
export const STORAGE_KEY = 'fm-theme-lab-picks';

export type Picks = Record<string, VariantId>;

/** The live picks, read off <html> rather than storage: the restore script has
 *  already applied storage to the attributes, and the attributes are what the
 *  stylesheet keys on, so they are the single source of truth. */
export function readPicks(): Picks {
  const picks: Picks = {};
  if (typeof document === 'undefined') return picks;
  for (const el of ELEMENTS) {
    const v = document.documentElement.getAttribute(`data-v-${el.key}`);
    if (isVariantId(v)) picks[el.key] = v;
  }
  return picks;
}

export function applyPicks(picks: Picks): void {
  for (const el of ELEMENTS) {
    const v = picks[el.key];
    if (v) document.documentElement.setAttribute(`data-v-${el.key}`, v);
    else document.documentElement.removeAttribute(`data-v-${el.key}`);
  }
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(picks));
  } catch {
    // storage unavailable (private mode): the pick still applies to this tab.
  }
}

/** `code=c table=d …` — what the operator pastes back to have picks baked in. */
export function summarize(picks: Picks): string {
  return ELEMENTS.map((el) => `${el.key}=${picks[el.key] ?? 'a'}`).join(' ');
}

/** Parses that same line back, so a summary can be replayed into the lab. */
export function parseSummary(line: string): Picks {
  const picks: Picks = {};
  const known = new Set(ELEMENTS.map((el) => el.key));
  for (const token of line.trim().split(/\s+/)) {
    const [key, value] = token.split('=');
    if (!known.has(key)) continue;
    if (isVariantId(value)) picks[key] = value;
  }
  return picks;
}

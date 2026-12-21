#!/usr/bin/env bun
// Bakes the operator's picks into app/global.css as plain, unconditional
// CSS — no `data-v-*` attribute selectors, no `html[...]` prefix, just the
// rule a real reader gets. Safe to run repeatedly: it replaces its own
// previous output block rather than appending duplicates.
//
// Usage (from website/):
//   bun run scripts/bake-variants.ts "code=b table=d callout=a"
//   bun run scripts/bake-variants.ts --file=picks.txt
//
// The picks string is the same `key=id key=id ...` format the picker's
// "Copy" button produces. Any element missing from it, or picked "a",
// is left alone — "a" never has rules to bake.
import { readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { isVariantId, ELEMENTS } from '../app/variants/config';
import type { Variant, VariantId } from '../app/variants/config';

function parsePicks(raw: string): Record<string, VariantId> {
  const picks: Record<string, VariantId> = {};
  for (const token of raw.trim().split(/\s+/).filter(Boolean)) {
    const [key, id] = token.split('=');
    if (key && isVariantId(id)) picks[key] = id;
  }
  return picks;
}

function readPicksArg(argv: string[]): string {
  const fileFlag = argv.find((a) => a.startsWith('--file='));
  if (fileFlag) return readFileSync(fileFlag.slice('--file='.length), 'utf8');
  const inline = argv.find((a) => !a.startsWith('--'));
  if (inline) return inline;
  console.error('usage: bun run scripts/bake-variants.ts "<picks summary>" | --file=<path>');
  process.exit(1);
}

const picks = parsePicks(readPicksArg(process.argv.slice(2)));

const baked: string[] = [];
for (const el of ELEMENTS) {
  const id = picks[el.key];
  if (!id || id === 'a') continue; // today's look — nothing to bake
  const variant = el.variants.find((v: Variant) => v.id === id);
  if (!variant?.rules?.length) continue;
  baked.push(`/* ${el.label}: variant ${id} — ${variant.label} */`);
  for (const rule of variant.rules) {
    const body = rule.css.map((decl: string) => `  ${decl}`).join('\n');
    baked.push(`${rule.selector} {\n${body}\n}`);
  }
  baked.push('');
}

const globalCssPath = path.join(path.dirname(fileURLToPath(import.meta.url)), '../app/global.css');
const src = readFileSync(globalCssPath, 'utf8');

const START =
  "/* theme-lab:baked:start — written by scripts/bake-variants.ts from the operator's picks; hand-edit freely, re-running bake only replaces this block. */";
const END = '/* theme-lab:baked:end */';

if (baked.length === 0) {
  console.log('no non-default picks to bake; leaving global.css untouched');
  process.exit(0);
}

const block = `${START}\n\n${baked.join('\n').trimEnd()}\n\n${END}`;
const startPattern = START.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const endPattern = END.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const existing = new RegExp(`${startPattern}[\\s\\S]*?${endPattern}`);

const next = existing.test(src) ? src.replace(existing, block) : `${src.trimEnd()}\n\n${block}\n`;
writeFileSync(globalCssPath, next);

const count = Object.values(picks).filter((id) => id !== 'a').length;
console.log(`baked ${count} non-default pick(s) into ${globalCssPath}`);

#!/usr/bin/env node
// Production build wrapper. `next build` (output: 'export') statically
// exports every route it finds under app/, with no way to exclude a fixed
// path via config — so to keep the /variants route out of website/out,
// this script:
//
//   1. renames app/variants/page.tsx out of the way (NOT the whole
//      directory — config.ts/previews.tsx/lab-css.ts stay put, so anything
//      else that imports them, e.g. scripts/bake-variants.ts, still
//      type-checks during `next build`'s own tsc pass). With no page.tsx,
//      Next never treats app/variants/ as a route at all — it's just an
//      unreferenced source directory, so theme-lab.css and config.ts never
//      reach any bundle either, with nothing else to strip;
//   2. strips the pre-paint restore `<script>` from app/layout.tsx and the
//      `@import` of theme-lab.css from app/global.css (both bracketed by
//      `theme-lab:start` / `theme-lab:end` marker comments);
//   3. runs `next build`;
//   4. restores both files and the page unconditionally in a `finally`,
//      and also on SIGINT/SIGTERM, so an interrupted build never leaves
//      /variants broken for the dev server watching the same files.
//
// `bun run dev` (package.json's "dev" script) never calls this: the dev
// server always sees the real, unstripped files.
import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pagePath = path.join(root, 'app/variants/page.tsx');
const pageBak = path.join(root, 'app/variants/.page.tsx.lab-bak');
const globalCss = path.join(root, 'app/global.css');
const layoutTsx = path.join(root, 'app/layout.tsx');

function stripSentinelBlock(src) {
  const lines = src.split('\n');
  const out = [];
  let skipping = false;
  for (const line of lines) {
    if (line.includes('theme-lab:start')) {
      skipping = true;
      continue;
    }
    if (line.includes('theme-lab:end')) {
      skipping = false;
      continue;
    }
    if (!skipping) out.push(line);
  }
  return out.join('\n');
}

const originalCss = readFileSync(globalCss, 'utf8');
const originalLayout = readFileSync(layoutTsx, 'utf8');
let movedPage = false;
let restored = false;

function restore() {
  if (restored) return;
  restored = true;
  writeFileSync(globalCss, originalCss);
  writeFileSync(layoutTsx, originalLayout);
  if (movedPage && existsSync(pageBak)) renameSync(pageBak, pagePath);
}

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => {
    restore();
    process.exit(1);
  });
}

try {
  if (existsSync(pagePath)) {
    renameSync(pagePath, pageBak);
    movedPage = true;
  }
  writeFileSync(globalCss, stripSentinelBlock(originalCss));
  writeFileSync(layoutTsx, stripSentinelBlock(originalLayout));

  const result = spawnSync('next', ['build'], { stdio: 'inherit', cwd: root, shell: process.platform === 'win32' });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 0;
} finally {
  restore();
}

#!/usr/bin/env node
// Copy the authored docs into the app's own tree.
//
// `docs/` at the repo root is the source: MDX plus the `meta.json` files that
// order the sidebar, written by hand since the bake. Next will not load a page
// that sits outside its own root, and a symlink does not help because
// resolution follows the real path, so the app keeps a copy under
// `content/docs/` and that copy is gitignored.
//
// This is a copy, not a conversion: what lands here is byte-for-byte what is in
// `docs/`. The markdown-to-MDX bridge this replaced is the thing the bake
// deleted, and nothing may be added here that changes content, or `docs/` stops
// being the thing an author can trust.
//
// `--watch` keeps it in step while the dev server runs.
import { cp, mkdir, rm } from 'node:fs/promises';
import { watch } from 'node:fs';
import path from 'node:path';

const root = path.join(import.meta.dirname, '..');
// DOCS_SRC points the preview at an alternative tree, which is how a proposed
// restructure is reviewed without touching docs/.
const src = path.resolve(root, '..', process.env.DOCS_SRC ?? 'docs');
const dest = path.join(root, 'content', 'docs');

// Files the site serves as files rather than pages, so `curl -fsSL <site>/install.sh | bash`
// is short enough to say out loud and put on a slide, where the raw.githubusercontent URL is
// not. The `.sh` is load-bearing: `trailingSlash: true` redirects an extensionless path to
// `/install/`, which a bare `curl` does not follow. Copied rather than hand-maintained so the
// published installer is always the one in scripts/.
const publicFiles = [
  ['scripts/install.sh', 'install.sh'],
  ['docs/lookup/configuration/bench_config.example.toml', 'reference/bench_config.example.toml'],
  ['docs/lookup/configuration/fm_config.example.toml', 'reference/fm_config.example.toml'],
];

async function sync() {
  await rm(dest, { recursive: true, force: true });
  await mkdir(path.dirname(dest), { recursive: true });
  await cp(src, dest, { recursive: true });

  for (const [from, to] of publicFiles) {
    const target = path.join(root, 'public', to);
    await mkdir(path.dirname(target), { recursive: true });
    await cp(path.resolve(root, '..', from), target);
  }
}

await sync();

if (process.argv.includes('--watch')) {
  let queued = null;
  watch(src, { recursive: true }, () => {
    // Editors write a file in several steps; one sync per burst is enough, and
    // a half-written page reaching Next shows up as a parse error in the UI.
    clearTimeout(queued);
    queued = setTimeout(() => {
      void sync().then(() => console.log('content synced'));
    }, 150);
  });
  console.log(`watching ${path.relative(root, src)}`);
}

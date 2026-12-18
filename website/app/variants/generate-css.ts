#!/usr/bin/env bun
// Regenerates theme-lab.css from config.ts. Run via `bun run lab:css` from
// website/ (see package.json) after editing app/variants/config.ts. Not a
// route — this file isn't named page.tsx, so Next never treats it as one.

import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { ELEMENTS } from './config';
import { buildLabCss } from './lab-css';

const out = path.join(path.dirname(fileURLToPath(import.meta.url)), 'theme-lab.css');
writeFileSync(out, buildLabCss(ELEMENTS));
console.log(`wrote ${out}`);

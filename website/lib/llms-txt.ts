import { readFileSync } from 'node:fs';
import { join } from 'node:path';

// scripts/generate_llms_txt.py bakes the upstream site into every link it
// writes. A fork, and every versioned directory of this site, is served from
// a different origin and basePath, so serving the file unchanged sends a
// reader of /v1.0/llms.txt to the unversioned upstream pages instead.
const GENERATED_PREFIX = 'https://opensource.rtcamp.com/Frappe-Manager';

const siteUrl = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://opensource.rtcamp.com';
const basePath = process.env.NEXT_BASE_PATH ?? '/Frappe-Manager';

export function readLlmsTxt(name: 'llms.txt' | 'llms-full.txt'): string {
  const path = join(process.cwd(), '..', 'docs', name);
  let text: string;
  try {
    text = readFileSync(path, 'utf-8');
  } catch {
    // Generated and gitignored, so a checkout that has not run
    // `just llms-txt` has no file. Failing the whole build over a listing
    // would make a clean clone unbuildable; the dev server says so instead.
    return `# ${name} has not been generated.\n#\n# Run: just llms-txt\n`;
  }
  const target = `${siteUrl.replace(/\/$/, '')}${basePath.replace(/\/$/, '')}`;
  return target === GENERATED_PREFIX ? text : text.split(GENERATED_PREFIX).join(target);
}

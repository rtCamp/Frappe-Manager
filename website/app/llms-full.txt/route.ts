import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export const revalidate = false;

// See app/llms.txt/route.ts: docs/llms-full.txt (generate_llms_txt.py) is
// the one source of truth, not the fumadocs-generated equivalent.
const LLMS_FULL_TXT = join(process.cwd(), '..', 'docs', 'llms-full.txt');

export async function GET() {
  return new Response(readFileSync(LLMS_FULL_TXT, 'utf-8'), {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}

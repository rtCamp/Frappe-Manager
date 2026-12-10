import { readLlmsTxt } from '@/lib/llms-txt';

export const revalidate = false;

// See app/llms.txt/route.ts: docs/llms-full.txt (generate_llms_txt.py) is
// the one source of truth, not the fumadocs-generated equivalent.
export async function GET() {
  return new Response(readLlmsTxt('llms-full.txt'), {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}

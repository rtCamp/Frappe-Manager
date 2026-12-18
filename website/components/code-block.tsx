'use client';

import { isValidElement, type ComponentProps, type ReactNode } from 'react';
import { CodeBlock as FumaCodeBlock, Pre } from 'fumadocs-ui/components/codeblock';

/** What a reader should see, not what shiki calls the grammar. */
const LANGUAGE_NAMES: Record<string, string> = {
  bash: 'shell',
  sh: 'shell',
  shell: 'shell',
  console: 'shell',
  toml: 'toml',
  json: 'json',
  yaml: 'yaml',
  yml: 'yaml',
  python: 'python',
  py: 'python',
  ini: 'ini',
  nginx: 'nginx',
  dockerfile: 'dockerfile',
  diff: 'diff',
  env: 'env',
};

/** Unhighlighted output blocks: a "plaintext" chip states nothing a reader
 *  cannot see, and 37 of them in a row is noise. */
const UNLABELLED = new Set(['plaintext', 'text', 'txt', 'plain']);

/** The language is only on the inner <code> as `language-x`: shiki strips it
 *  from <pre>, and fumadocs' CodeBlock never sees it. */
function languageOf(children: ReactNode): string | undefined {
  if (!isValidElement<{ className?: string }>(children)) return undefined;
  const match = /language-([\w-]+)/.exec(children.props.className ?? '');
  if (!match || UNLABELLED.has(match[1])) return undefined;
  return LANGUAGE_NAMES[match[1]] ?? match[1];
}

export function CodeBlock({ children, title, ...props }: ComponentProps<typeof FumaCodeBlock>) {
  return (
    <FumaCodeBlock {...props} title={title ?? languageOf(children)} data-plain-title={title ? undefined : ''}>
      <Pre>{children}</Pre>
    </FumaCodeBlock>
  );
}

/** Inline code never breaks mid-token: `--apps` splitting across lines after
 *  its own hyphen reads as two flags. Only the long spans (a full command
 *  line, a path) may wrap, since nowrap would push those past the column --
 *  measured: 5,973 of 6,561 spans are 25 characters or fewer. */
export function InlineCode({ className, children, ...props }: ComponentProps<'code'>) {
  if (className?.includes('language-')) return <code className={className} {...props}>{children}</code>;
  const long = typeof children === 'string' && children.length > 30;
  return (
    <code className={`${className ?? ''} ${long ? 'whitespace-normal [overflow-wrap:anywhere]' : 'whitespace-nowrap'}`.trim()} {...props}>
      {children}
    </code>
  );
}

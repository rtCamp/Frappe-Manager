// Theme lab elements — typeface. See elements/text.ts for the shared rules.
//
// `app/layout.tsx` loads Inter via `next/font/google` and applies it as a
// class on <html>; we never touch that file. Every variant here works at
// the plain-CSS level instead, overriding `font-family` (and, where it earns
// its keep, `font-size` / `line-height` / `letter-spacing`) on `body` (so it
// cascades to nav, sidebar and page chrome, not just `.prose`), on
// `.prose p` for body-copy size/leading, on the heading selectors for
// display treatments, and on the two code surfaces (`.prose :not(pre) >
// code` for inline, `figure.shiki code` for blocks) for the two variants
// where code is deliberately NOT the body face.
import type { ElementConfig } from '../config';

export const FONT_ELEMENTS: ElementConfig[] = [
  {
    key: 'font',
    label: 'Typeface',
    why: 'Every one of the ~74 pages is set in Inter; reference/configuration alone carries 521 inline codes and dozens of headings that all inherit whatever body face is chosen here.',
    previewId: 'code',
    variants: [
      { id: 'a', label: 'Inter, system-first (today)' },
      {
        id: 'b',
        label: 'System UI stack',
        note: 'Pure OS font — San Francisco on Mac, Segoe UI on Windows, Roboto on Android/Chrome OS. No fetch, no fallback flash, guaranteed present.',
        rules: [
          {
            selector: 'body',
            css: [
              "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif !important;",
            ],
          },
        ],
      },
      {
        id: 'c',
        label: 'Humanist sans',
        note: 'Seravek / Gill Sans Nova on macOS, Corbel on Windows, Noto Sans elsewhere — rounder, warmer letterforms than the plain system stack, still zero network fetch.',
        rules: [
          {
            selector: 'body',
            css: [
              "font-family: Seravek, 'Gill Sans Nova', Corbel, 'Noto Sans', 'Segoe UI', sans-serif !important;",
            ],
          },
        ],
      },
      {
        id: 'd',
        label: 'Geometric sans',
        note: 'Futura / Century Gothic where installed (mostly macOS); falls back to the system stack on most Windows and Linux boxes, where those aren\'t bundled.',
        rules: [
          {
            selector: 'body',
            css: ["font-family: Futura, 'Century Gothic', 'URW Gothic', 'Avenir Next', sans-serif !important;"],
          },
        ],
      },
      {
        id: 'e',
        label: 'Serif body, sans headings',
        note: 'Georgia/Cambria carries paragraphs; headings switch to the system-sans stack for contrast — both native, no webfont.',
        rules: [
          {
            selector: 'body',
            css: ["font-family: Georgia, Cambria, 'Times New Roman', Times, serif !important;"],
          },
          {
            selector: '.prose h1, .prose h2, .prose h3, .prose h4',
            css: [
              "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;",
              'font-weight: 700;',
            ],
          },
        ],
      },
      {
        id: 'f',
        label: 'Serif throughout',
        note: 'One serif face carries headings and body alike; body also grows a touch, as printed serif text usually runs larger than sans.',
        rules: [
          {
            selector: 'body',
            css: ["font-family: 'Iowan Old Style', 'Palatino Linotype', Palatino, Georgia, serif !important;"],
          },
          { selector: '.prose p', css: ['font-size: 1.05rem;', 'line-height: 1.75;'] },
        ],
      },
      {
        id: 'g',
        label: 'Mono display headings, dense body',
        note: "Headings switch to the system monospace stack for a technical-manual feel; body stays Inter but tightens a notch so loud headings don't fight loose paragraphs.",
        rules: [
          {
            selector: '.prose h1, .prose h2, .prose h3, .prose h4',
            css: [
              "font-family: ui-monospace, 'SF Mono', 'Cascadia Code', Consolas, monospace !important;",
              'letter-spacing: -0.01em;',
              'font-weight: 700;',
            ],
          },
          { selector: '.prose p', css: ['font-size: 0.9rem;', 'line-height: 1.6;'] },
        ],
      },
      {
        id: 'h',
        label: 'Larger, looser body',
        note: 'Same Inter face, just bigger and airier — fewer words per line.',
        rules: [{ selector: '.prose p', css: ['font-size: 1.125rem;', 'line-height: 1.9;'] }],
      },
      {
        id: 'i',
        label: 'Tighter, denser body',
        note: 'Same face, smaller and tighter — more reference text fits on one screen.',
        rules: [
          {
            selector: '.prose p',
            css: ['font-size: 0.9375rem;', 'line-height: 1.5;', 'letter-spacing: -0.003em;'],
          },
        ],
      },
      {
        id: 'j',
        label: 'Monospace body (terminal docs)',
        note: 'Every word on the page, not just code, set in the system monospace stack; inline code now blends into the surrounding prose instead of standing out.',
        rules: [
          {
            selector: 'body',
            css: [
              "font-family: ui-monospace, 'SF Mono', 'Cascadia Code', 'Fira Code', Menlo, Consolas, monospace !important;",
            ],
          },
          { selector: '.prose p', css: ['font-size: 0.95rem;', 'line-height: 1.7;'] },
        ],
      },
      {
        id: 'k',
        label: 'High-legibility / dyslexia-friendly',
        note: 'Atkinson Hyperlegible if the OS or browser already has it; otherwise Verdana/Tahoma — wide, open-counter faces. Extra tracking, size and leading follow standard low-vision/dyslexia guidance.',
        rules: [
          {
            selector: 'body',
            css: [
              "font-family: 'Atkinson Hyperlegible', Verdana, Tahoma, 'Trebuchet MS', sans-serif !important;",
              'letter-spacing: 0.01em;',
            ],
          },
          { selector: '.prose p', css: ['font-size: 1.0625rem;', 'line-height: 2;'] },
        ],
      },
      {
        id: 'l',
        label: 'System body, JetBrains Mono code',
        note: 'System-UI prose paired with JetBrains Mono for every code span and block — a deliberately different face for code than for body text, falling back to the native mono stack where JetBrains isn\'t installed.',
        rules: [
          {
            selector: 'body',
            css: ["font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif !important;"],
          },
          {
            selector: '.prose :not(pre) > code',
            css: [
              "font-family: 'JetBrains Mono', ui-monospace, 'Cascadia Code', 'SF Mono', Consolas, monospace !important;",
              'font-size: 0.85em;',
            ],
          },
          {
            selector: 'figure.shiki code',
            css: [
              "font-family: 'JetBrains Mono', ui-monospace, 'Cascadia Code', 'SF Mono', Consolas, monospace !important;",
            ],
          },
        ],
      },
      {
        id: 'm',
        label: 'Serif body, crisp mono code',
        note: 'Serif "book" body text against a crisp, slightly condensed system mono for code — the classic text-heavy-reference pairing; falls back to Georgia/system mono where the first choices aren\'t installed.',
        rules: [
          {
            selector: 'body',
            css: ["font-family: Charter, 'Iowan Old Style', Georgia, 'Times New Roman', serif !important;"],
          },
          {
            selector: '.prose :not(pre) > code',
            css: [
              "font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace !important;",
              'font-size: 0.8em;',
              'letter-spacing: -0.01em;',
            ],
          },
          {
            selector: 'figure.shiki code',
            css: ["font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace !important;", 'font-size: 0.9em;'],
          },
        ],
      },
    ],
  },
];

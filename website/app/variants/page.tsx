// TEMPORARY — the theme lab picker. Each row below sets a data-v-<element>
// attribute on <html>, which the generated stylesheet (theme-lab.css, built
// from config.ts by `bun run lab:css`) and the pre-paint restore script in
// app/layout.tsx key off of. Variant "a" is always today's look, so picking
// nothing changes nothing.
//
// This whole route is dev-only: scripts/build.mjs removes app/variants/
// before `next build` runs and restores it after, so none of this reaches
// website/out. See that script for how.
//
// Adding a row here means adding ONE object to ELEMENTS in config.ts (plus a
// preview in previews.tsx if it's a new element) — nothing in this file
// changes.
'use client';

import { useState } from 'react';
import { DocsBody, DocsPage, DocsTitle } from 'fumadocs-ui/layouts/docs/page';
import { ELEMENTS, isVariantId } from './config';
import type { VariantId } from './config';
import { PREVIEWS } from './previews';

// Same key the inline script in app/layout.tsx reads before first paint.
const STORAGE_KEY = 'fm-theme-lab-picks';

function readPicks(): Record<string, VariantId> {
  const picks: Record<string, VariantId> = {};
  if (typeof document === 'undefined') return picks;
  for (const el of ELEMENTS) {
    const v = document.documentElement.getAttribute(`data-v-${el.key}`);
    if (isVariantId(v)) picks[el.key] = v;
  }
  return picks;
}

export default function Variants() {
  const [picks, setPicks] = useState<Record<string, VariantId>>(() => readPicks());
  const [copied, setCopied] = useState(false);

  function choose(key: string, variant: VariantId) {
    document.documentElement.setAttribute(`data-v-${key}`, variant);
    const next = { ...picks, [key]: variant };
    setPicks(next);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      // storage unavailable (private mode, etc.) — the pick still applies
      // for this tab, it just won't survive a reload.
    }
  }

  const summary = ELEMENTS.map((el) => `${el.key}=${picks[el.key] ?? 'a'}`).join(' ');

  function copySummary() {
    navigator.clipboard?.writeText(summary).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  }

  return (
    <DocsPage>
      <DocsTitle>Theme lab</DocsTitle>
      <DocsBody>
        <p>
          Pick a variant per row. It applies to this page and every real docs page immediately,
          and survives navigation and reload. Variant <strong>a</strong> is always today&apos;s
          look.
        </p>

        <div
          style={{
            position: 'sticky',
            top: 0,
            zIndex: 10,
            display: 'flex',
            alignItems: 'baseline',
            gap: 10,
            flexWrap: 'wrap',
            margin: '1rem 0 2rem',
            padding: '0.6rem 0.9rem',
            background: 'var(--color-fd-card)',
            border: '1px solid var(--color-fd-border)',
            borderRadius: 8,
          }}
        >
          <code style={{ fontSize: '0.85rem' }}>{summary}</code>
          <button
            type="button"
            onClick={copySummary}
            className="not-prose"
            style={{
              fontSize: '0.75rem',
              border: '1px solid var(--color-fd-border)',
              borderRadius: 6,
              padding: '2px 8px',
              background: 'var(--color-fd-background)',
              cursor: 'pointer',
            }}
          >
            {copied ? 'Copied' : 'Copy'}
          </button>
        </div>

        {ELEMENTS.map((el) => {
          const current = picks[el.key] ?? 'a';
          const preview = PREVIEWS[el.previewId];
          return (
            <section key={el.key} style={{ margin: '2.25rem 0' }}>
              <h2 style={{ marginBottom: '0.25rem' }}>{el.label}</h2>
              <p
                style={{
                  margin: '0 0 0.75rem',
                  fontSize: '0.8125rem',
                  color: 'var(--color-fd-muted-foreground)',
                }}
              >
                {el.why}
              </p>
              <div
                role="radiogroup"
                aria-label={el.label}
                style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem 1.25rem', marginBottom: '1rem' }}
              >
                {el.variants.map((v) => (
                  <label
                    key={v.id}
                    style={{
                      display: 'flex',
                      alignItems: 'baseline',
                      gap: 6,
                      fontSize: '0.8125rem',
                      color: 'var(--color-fd-muted-foreground)',
                      cursor: 'pointer',
                    }}
                  >
                    <input
                      type="radio"
                      name={el.key}
                      value={v.id}
                      checked={current === v.id}
                      onChange={() => choose(el.key, v.id)}
                    />
                    <span style={{ fontFamily: 'ui-monospace, monospace', fontWeight: 600 }}>
                      {v.id}
                    </span>
                    <span>
                      {v.label}
                      {v.note ? <> — {v.note}</> : null}
                    </span>
                  </label>
                ))}
              </div>
              <div
                style={{
                  border: '1px dashed var(--color-fd-border)',
                  borderRadius: 8,
                  padding: '1rem 1.25rem',
                }}
              >
                {preview ? preview() : null}
              </div>
            </section>
          );
        })}
      </DocsBody>
    </DocsPage>
  );
}

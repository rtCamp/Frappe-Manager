// The floating theme lab: a drawer that applies variants to the page you are
// already reading, so a pick is judged on real content instead of a preview.
//
// It SHIPS, but stays hidden until someone finds it, so a reader never meets a
// control meant for whoever is designing the site. Three ways in, all of them
// things a developer tries and a reader does not: the Konami code, the
// `?lab` query string, and the shortcut the console hint names. The unlock is
// remembered, so it only has to be found once per browser.
//
// Adding a row means adding ONE object to ELEMENTS in config.ts; nothing here
// changes.
'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { usePathname, useRouter } from 'next/navigation';
import { ELEMENTS, VARIANT_IDS } from './config';
import { FIND, flash, routePath, visibleMatches } from './lab-find';
import type { VariantId } from './config';
import { applyPicks, parseSummary, readPicks, summarize, type Picks } from './lab-store';



const UNLOCK_KEY = 'fm-theme-lab-unlocked';
const KONAMI = [
  'ArrowUp','ArrowUp','ArrowDown','ArrowDown',
  'ArrowLeft','ArrowRight','ArrowLeft','ArrowRight',
  'b','a',
];

export default function LabPanel() {
  const [unlocked, setUnlocked] = useState(false);
  const [open, setOpen] = useState(false);
  const [picks, setPicks] = useState<Picks>({});
  const [filter, setFilter] = useState('');
  const [copied, setCopied] = useState(false);
  const [hover, setHover] = useState<{ key: string; id: VariantId } | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const router = useRouter();
  const pathname = usePathname();

  // The attributes only exist after the restore script has run, so the first
  // read has to happen on the client, not in the initial state.
  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    setPicks(readPicks());
    setLoaded(true);
  }, []);

  // One place restores the committed look: a hover that ends by any route --
  // mouseleave, the pointer jumping to another row, the drawer closing -- must
  // not leave the preview applied.
  useEffect(() => {
    // `loaded` is STATE, not a ref: a ref flips during the same pass in which
    // `picks` is still the empty initial value, so the first apply would strip
    // the attributes the pre-paint script just set and write {} over the saved
    // picks. Batched with setPicks, so loaded === true implies picks is read.
    if (!loaded) return;
    if (hover) document.documentElement.setAttribute(`data-v-${hover.key}`, hover.id);
    else applyPicks(picks);
  }, [hover, picks, loaded]);

  // The three ways in, plus the hint. The console line is the one a developer
  // actually finds: it is printed on every page, and nobody else opens devtools.
  useEffect(() => {
    const already =
      localStorage.getItem(UNLOCK_KEY) === '1' ||
      new URLSearchParams(window.location.search).has('lab');
    if (already) {
      setUnlocked(true);
      localStorage.setItem(UNLOCK_KEY, '1');
      return;
    }
    console.log('%cfmx docs%c  theme lab: press \u2318\u21e7L, or the Konami code', 'font-weight:700', 'color:#999');
  }, []);

  const progress = useRef(0);

  useEffect(() => {
    function unlock() {
      setUnlocked(true);
      setOpen(true);
      try {
        localStorage.setItem(UNLOCK_KEY, '1');
      } catch {
        // storage unavailable: the lab still opens for this tab.
      }
    }

    function onKey(e: KeyboardEvent) {
      if (e.key.toLowerCase() === 'l' && e.shiftKey && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        unlock();
        setOpen((v) => !v);
        return;
      }
      if (e.key === 'Escape') setOpen(false);

      // Typing in the search box or the branch field must not count toward the
      // sequence, or `a` and `b` in a branch name would arm it.
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)) return;
      const want = KONAMI[progress.current];
      progress.current = e.key === want || e.key.toLowerCase() === want ? progress.current + 1 : 0;
      if (progress.current === KONAMI.length) {
        progress.current = 0;
        unlock();
      }
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Counted per page so a row can say "show one (47)" or offer a page that has
  // some. Recounted on navigation, since the drawer outlives the page.
  useEffect(() => {
    function recount() {
      const next: Record<string, number> = {};
      for (const el of ELEMENTS) {
        const target = FIND[el.key];
        next[el.key] = target ? visibleMatches(target.selector).length : 0;
      }
      setCounts(next);
    }
    recount();
    // Mermaid renders its svg client-side after hydration, so a single count at
    // mount reports 0 diagrams on a page that has four.
    const later = setTimeout(recount, 1500);
    return () => clearTimeout(later);
  }, [pathname, open]);

  // A rotating cursor per element, so repeated clicks walk through the real
  // instances instead of landing on the same one.
  const cursor = useRef<Record<string, number>>({});

  const jumpTo = useCallback(
    (key: string) => {
      const target = FIND[key];
      if (!target || (target.pages.length === 0 && visibleMatches(target.selector).length === 0)) return;
      const matches = visibleMatches(target.selector);
      const n = (cursor.current[key] ?? -1) + 1;

      // Walked every instance on this page: move to the next page that has the
      // element rather than looping back to the first one here. The page index
      // rides in sessionStorage because the component remounts on navigation.
      if (n >= matches.length) {
        cursor.current[key] = -1;
        const here = target.pages.indexOf(routePath(pathname));
        const next = target.pages[(here + 1) % target.pages.length];
        if (next && next !== routePath(pathname)) {
          router.push(`${next}?lab-find=${key}`);
          return;
        }
        if (matches.length === 0) return;
      }
      cursor.current[key] = n >= matches.length ? 0 : n;
      flash(matches[cursor.current[key]]);
    },
    [router, pathname],
  );

  // Arriving from a "find a page" jump: show one as soon as the page renders.
  useEffect(() => {
    const key = new URLSearchParams(window.location.search).get('lab-find');
    if (!key || !FIND[key]) return;
    const timer = setTimeout(() => {
      const matches = visibleMatches(FIND[key].selector);
      if (matches.length > 0) {
        setOpen(true);
        cursor.current[key] = 0;
        flash(matches[0]);
      }
    }, 400);
    return () => clearTimeout(timer);
  }, [pathname]);

  const commit = useCallback((next: Picks) => {
    setPicks(next);
    applyPicks(next);
  }, []);

  const summary = summarize(picks);
  const changed = ELEMENTS.filter((el) => picks[el.key] && picks[el.key] !== 'a').length;

  const rows = ELEMENTS.filter((el) => {
    const q = filter.trim().toLowerCase();
    return !q || el.key.includes(q) || el.label.toLowerCase().includes(q);
  });

  // Nothing renders for a reader who has not found it: no pill, no drawer, no
  // attribute on <html> beyond whatever they picked (which they cannot have).
  if (!unlocked) return null;

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        title="Theme lab (⌘⇧L)"
        className="fixed bottom-4 right-4 z-[60] flex items-center gap-2 rounded-full border border-fd-border bg-fd-card px-3 py-2 text-xs font-medium shadow-lg hover:bg-fd-accent"
      >
        <span
          aria-hidden
          className="size-3 rounded-full"
          style={{ background: 'linear-gradient(115deg, #ff6e42, #AB3A6C)' }}
        />
        Theme lab
        {changed > 0 ? (
          <span className="rounded-full bg-fd-primary/15 px-1.5 text-[10px] text-fd-primary">{changed}</span>
        ) : null}
      </button>

      {open ? (
        <aside className="fixed inset-y-0 right-0 z-[60] flex w-[min(380px,92vw)] flex-col border-l border-fd-border bg-fd-card shadow-2xl">
          <header className="flex items-center gap-2 border-b border-fd-border px-3 py-2">
            <strong className="text-sm">Theme lab</strong>
            <span className="text-xs text-fd-muted-foreground">
              {changed} of {ELEMENTS.length} changed
            </span>
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="ml-auto rounded px-2 py-1 text-xs hover:bg-fd-accent"
            >
              Close
            </button>
          </header>

          <div className="border-b border-fd-border px-3 py-2">
            <input
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Filter elements…"
              className="w-full rounded border border-fd-border bg-transparent px-2 py-1 text-xs outline-none focus:border-fd-primary"
            />
          </div>

          <div className="flex-1 overflow-y-auto px-3 py-2" onMouseLeave={() => setHover(null)}>
            {rows.map((el) => {
              const current = picks[el.key] ?? 'a';
              const shown = hover?.key === el.key ? hover.id : current;
              const active = el.variants.find((v) => v.id === shown);
              const found = counts[el.key];
              return (
                <div key={el.key} className="border-b border-fd-border/60 py-2 last:border-0">
                  <div className="flex items-baseline gap-2">
                    <span className="text-xs font-medium">{el.label}</span>
                    <code className="text-[10px] text-fd-muted-foreground">{el.key}</code>
                    <button
                      type="button"
                      onClick={() => jumpTo(el.key)}
                      disabled={!found && (FIND[el.key]?.pages.length ?? 0) === 0}
                      title={
                        found
                          ? `Walk the ${found} on this page, then move to ${FIND[el.key]?.pages.length ?? 0} known pages`
                          : (FIND[el.key]?.pages.length ?? 0) > 0
                            ? `None here — open ${FIND[el.key]?.pages[0]} and show one`
                            : 'No page uses this component yet'
                      }
                      className="ml-auto rounded border border-fd-border px-1.5 py-0.5 text-[10px] hover:bg-fd-accent disabled:opacity-40 disabled:hover:bg-transparent"
                    >
                      {found ? `next (${found})` : (FIND[el.key]?.pages.length ?? 0) > 0 ? 'other page' : 'unused'}
                    </button>
                  </div>
                  <div className="mt-1.5 grid grid-cols-6 gap-1">
                    {VARIANT_IDS.filter((id) => el.variants.some((v) => v.id === id)).map((id) => (
                      <button
                        key={id}
                        type="button"
                        onClick={() => commit({ ...picks, [el.key]: id })}
                        // Hovering applies the variant to <html> straight away, so the page
                        // behind the drawer shows the change before it is committed; leaving
                        // the button puts the committed pick back.
                        onMouseEnter={() => setHover({ key: el.key, id })}
                        onMouseLeave={() => setHover(null)}
                        onFocus={() => setHover({ key: el.key, id })}
                        onBlur={() => setHover(null)}
                        title={el.variants.find((v) => v.id === id)?.label}
                        className={
                          'rounded border px-1 py-1 text-[11px] ' +
                          (current === id
                            ? 'border-fd-primary bg-fd-primary/10 text-fd-primary'
                            : 'border-fd-border hover:bg-fd-accent')
                        }
                      >
                        {id}
                      </button>
                    ))}
                  </div>
                  <p className="mt-1 text-[11px] leading-snug text-fd-muted-foreground">
                    {active?.label}
                    {hover?.key === el.key ? <span className="text-fd-primary"> — hovering</span> : null}
                  </p>
                  {hover?.key === el.key && active?.note ? (
                    <p className="mt-1 text-[10px] leading-snug text-fd-muted-foreground">{active.note}</p>
                  ) : null}
                </div>
              );
            })}
          </div>

          <footer className="space-y-2 border-t border-fd-border px-3 py-2">
            <code className="block break-all rounded bg-fd-muted px-2 py-1 text-[10px] leading-relaxed">{summary}</code>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => {
                  navigator.clipboard?.writeText(summary).then(() => {
                    setCopied(true);
                    setTimeout(() => setCopied(false), 1500);
                  });
                }}
                className="flex-1 rounded border border-fd-border px-2 py-1 text-xs hover:bg-fd-accent"
              >
                {copied ? 'Copied' : 'Copy picks'}
              </button>
              <button
                type="button"
                onClick={() => {
                  const line = window.prompt('Paste a picks line', summary);
                  if (line) commit(parseSummary(line));
                }}
                className="rounded border border-fd-border px-2 py-1 text-xs hover:bg-fd-accent"
              >
                Paste
              </button>
              <button
                type="button"
                onClick={() => commit({})}
                className="rounded border border-fd-border px-2 py-1 text-xs hover:bg-fd-accent"
              >
                Reset
              </button>
            </div>
          </footer>
        </aside>
      ) : null}
    </>
  );
}

'use client';

import { useEffect, useState } from 'react';
import { usePathname } from 'fumadocs-core/framework';
import { ChevronDown } from 'lucide-react';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from 'fumadocs-ui/components/ui/popover';
import { buttonVariants } from 'fumadocs-ui/components/ui/button';
import { cn } from '@/lib/cn';

interface VersionEntry {
  version: string;
  title: string;
  aliases: string[];
}

// `NEXT_PUBLIC_BASE_PATH` (see next.config.mjs) is *this build's own*
// versioned path, e.g. `/Frappe-Manager/v1.0.0` or `/Frappe-Manager/dev`.
// `versions.json` is written once per branch root (see
// .github/workflows/docs-next.yml), one path segment above every version
// directory -- mike-published ones included, since they publish to the same
// gh-pages root. Stripping the last segment off our own basePath gets us
// there without hardcoding the repo name.
const basePath = process.env.NEXT_PUBLIC_BASE_PATH ?? '';
const siteRoot = basePath.replace(/\/[^/]*\/?$/, '');
const currentSlug = basePath.slice(siteRoot.length).replace(/\//g, '');

export default function VersionSwitcher() {
  const pathname = usePathname();
  const [versions, setVersions] = useState<VersionEntry[] | null>(null);
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetch(`${siteRoot}/versions.json`)
      .then((res) => (res.ok ? (res.json() as Promise<VersionEntry[]>) : null))
      .then((data) => {
        if (!cancelled) setVersions(data);
      })
      .catch(() => {
        if (!cancelled) setVersions(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!versions || versions.length === 0) return null;

  const current = versions.find(
    (v) => v.version === currentSlug || v.aliases.includes(currentSlug),
  );

  async function switchTo(entry: VersionEntry) {
    setOpen(false);
    setPending(entry.version);
    const targetRoot = `${siteRoot}/${entry.version}`;
    // The target version is a separate static export, not a client-side
    // route -- mike's versions are literally different builds published to
    // sibling directories on the same branch, and so is ours (see
    // docs-next.yml). A full navigation is the only way to cross that
    // boundary; keep the reader on the same page if the target has it,
    // otherwise land them on that version's root rather than a 404.
    const candidate = `${targetRoot}${pathname}`;
    // Optimistic default: only a confirmed 404 sends the reader to the
    // version root. A thrown fetch (offline reader, a CORS-blocked HEAD, a
    // slow/unreachable edge) is not evidence the page is missing, so fall
    // through to navigating the real candidate URL and let the browser's
    // own request -- not a guess here -- decide what the reader sees.
    let exists = true;
    try {
      const res = await fetch(candidate, { method: 'HEAD' });
      exists = res.ok;
    } catch {
      // network/CORS failure: keep the optimistic `exists`
    }
    window.location.href = exists ? candidate : `${targetRoot}/`;
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger
        className={cn(
          buttonVariants({ variant: 'secondary' }),
          'gap-1.5 text-xs text-fd-muted-foreground',
        )}
      >
        {current?.title ?? currentSlug ?? 'version'}
        <ChevronDown className="size-3" />
      </PopoverTrigger>
      <PopoverContent className="flex w-48 flex-col gap-0.5 p-1">
        {versions.map((entry) => (
          <button
            key={entry.version}
            type="button"
            disabled={pending !== null}
            onClick={() => switchTo(entry)}
            className={cn(
              'rounded-lg px-2 py-1.5 text-start text-sm transition-colors',
              entry === current
                ? 'bg-fd-primary/10 text-fd-primary'
                : 'text-fd-muted-foreground hover:bg-fd-accent hover:text-fd-accent-foreground',
            )}
          >
            {entry.title}
            {entry.aliases.length > 0 ? ` (${entry.aliases.join(', ')})` : ''}
          </button>
        ))}
      </PopoverContent>
    </Popover>
  );
}

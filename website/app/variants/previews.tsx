// JSX preview renderers, keyed by the `previewId` each config.ts entry names.
// Kept separate from config.ts so that module stays pure data (no React/JSX
// runtime needed), importable by the plain Bun scripts that generate the lab
// stylesheet and bake picks into global.css.
//
// Adding a preview for a new element: add a `previewId: () => ReactNode`
// entry here matching the `previewId` used in config.ts. Nothing else needs
// to change — the picker (page.tsx) looks it up by id.
'use client';

import type { ReactNode } from 'react';
import { Callout } from 'fumadocs-ui/components/callout';
import { Card, Cards } from 'fumadocs-ui/components/card';
import { Step, Steps } from 'fumadocs-ui/components/steps';
import { CodeBlock, Pre } from 'fumadocs-ui/components/codeblock';
import { Text, Search, ChevronDown } from 'lucide-react';
import { Mermaid } from '@/components/mermaid';
import { PropertyMeta } from '@/components/property-meta';
import { Option, OptionList } from '@/components/option-list';
import { Arg, ArgList } from '@/components/arg-list';

// The port-80 warning from docs/guides/hosting.md, used verbatim as both the
// callout preview and (as a plain paragraph) the inline-code preview — the
// same real sentence covers both, several inline codes per paragraph like
// the rest of the corpus.
function Port80Body() {
  return (
    <>
      The CA connects to port 80 at the domain&apos;s public name to validate it, and nothing on
      this host can change that. <code>fmx ssl add --challenge http01</code> is refused once{' '}
      <code>fmx services ports</code> has moved off 80, naming the alternatives:{' '}
      <code>--challenge dns01</code>, <code>--dev</code>, or <code>--custom</code>.
    </>
  );
}

export const PREVIEWS: Record<string, () => ReactNode> = {
  code: () => (
    <p>
      <Port80Body />
    </p>
  ),
  codeblock: () => (
    <CodeBlock>
      <Pre>{'$ fmx create BENCH(/SITE) [OPTIONS]'}</Pre>
    </CodeBlock>
  ),
  table: () => (
    <table>
      <thead>
        <tr>
          <th>End state</th>
          <th>What happens</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>Unwound</td>
          <td>
            Something failed after compose was re-pinned and maintenance/draining started, but
            before any site&apos;s schema moved: a drain timeout, an unreachable queue, or a
            target image too old to carry fmx&apos;s own drain logic at all. Compose, the
            maintenance page and the workers are all put back; the old stack never stopped
            serving.
          </td>
        </tr>
        <tr>
          <td>Deployed</td>
          <td>New image live, recorded as current, previous rotated.</td>
        </tr>
      </tbody>
    </table>
  ),
  callout: () => (
    <Callout type="warn" title="Moving off port 80 breaks Let's Encrypt HTTP-01">
      <Port80Body />
    </Callout>
  ),
  heading: () => (
    <>
      <h2>4. Add HTTPS</h2>
      <h3>DNS-01 and wildcard certificates</h3>
    </>
  ),
  toc: () => (
    <div id="nd-toc" style={{ position: 'static', width: 240, padding: '0.5rem 0 0' }}>
      <h3
        id="toc-title"
        className="inline-flex items-center gap-1.5 text-sm text-fd-muted-foreground"
      >
        <Text className="size-4" /> On this page
      </h3>
      <div className="relative flex flex-col" style={{ paddingInlineStart: 2 }}>
        <svg
          aria-hidden
          style={{ position: 'absolute', insetInlineStart: 0, top: 0, height: '100%', width: 10 }}
        >
          <line x1="5" y1="0" x2="5" y2="100%" stroke="currentColor" strokeWidth={1} className="stroke-fd-foreground/10" />
        </svg>
        <a
          href="#global-configuration"
          data-active="false"
          className="prose prose-sm relative py-1.5 text-fd-muted-foreground hover:text-fd-accent-foreground transition-colors data-[active=true]:text-fd-primary"
          style={{ paddingInlineStart: 14 }}
        >
          Global configuration
        </a>
        <a
          href="#ngrok-auth-token"
          data-active="false"
          className="prose prose-sm relative py-1.5 text-fd-muted-foreground hover:text-fd-accent-foreground transition-colors data-[active=true]:text-fd-primary"
          style={{ paddingInlineStart: 14 }}
        >
          ngrok_auth_token
        </a>
        <a
          href="#global-dns-providers"
          data-active="true"
          className="prose prose-sm relative py-1.5 text-fd-muted-foreground hover:text-fd-accent-foreground transition-colors data-[active=true]:text-fd-primary"
          style={{ paddingInlineStart: 14 }}
        >
          ssl.dns_providers
        </a>
      </div>
    </div>
  ),
  cards: () => (
    <Cards>
      <Card title="Up and running in minutes" href="/getting-started/quick-start">
        One command creates a Frappe bench and starts it: containers, database, workers, and web
        server.
      </Card>
      <Card title="HTTPS in one command" href="/guides/ssl">
        Issue a Let&apos;s Encrypt certificate for any bench domain with <code>fmx ssl add</code>,
        over HTTP-01 or DNS-01.
      </Card>
    </Cards>
  ),
  propertymeta: () => (
    <>
      <h3>
        <code>ssl.dns_providers</code>
      </h3>
      <PropertyMeta
        defaultValue="(none)"
        type="`table of tables`"
        fileKey="`[ssl.dns_providers.<label>]`"
      />
    </>
  ),
  optionlist: () => (
    <>
      <ArgList>
        <Arg name="BENCH(/SITE)" required>
          Bench to create, or BENCH/SITE to add a site to a bench that already exists.
        </Arg>
      </ArgList>
      <OptionList>
        <Option flag="-e, --environment" placeholder="[prod|dev]" default="dev">
          Bench environment; sets the dev-mode and restart defaults.
        </Option>
        <Option flag="-a, --apps" placeholder="TEXT">
          App to install: appname or owner/repo, optional :branch (repeatable).
        </Option>
        <Option flag="--bench-only" default="false">
          Create the bench with no site in it.
        </Option>
      </OptionList>
    </>
  ),
  footer: () => (
    <div className="@container grid gap-4 grid-cols-2">
      <a
        href="#"
        className="flex flex-col gap-2 rounded-lg border p-4 text-sm transition-colors hover:bg-fd-accent/80"
      >
        <div className="inline-flex items-center gap-1.5 font-medium">
          <span aria-hidden>←</span>
          <p>Before you install</p>
        </div>
      </a>
      <a
        href="#"
        className="flex flex-col gap-2 rounded-lg border p-4 text-sm transition-colors hover:bg-fd-accent/80 text-end"
      >
        <div className="inline-flex items-center gap-1.5 font-medium flex-row-reverse">
          <span aria-hidden>→</span>
          <p>Quick start</p>
        </div>
      </a>
    </div>
  ),
  steps: () => (
    <Steps>
      <Step>
        <p>
          <strong>Bake the first image.</strong> No bench needed yet.
        </p>
      </Step>
      <Step>
        <p>
          <strong>Create the image bench from it.</strong>
        </p>
      </Step>
    </Steps>
  ),
  links: () => (
    <p>
      Frappe cannot open such a site, so it can be listed and routed while no command can act on
      it, and it is skipped when fmx decides which site is the bench&apos;s{' '}
      <a href="/reference/configuration#primary-site">primary</a>.
    </p>
  ),
  sidebar: () => (
    <div
      id="nd-sidebar"
      style={{ position: 'static', width: '100%', maxWidth: 260, inset: 'auto' }}
      className="flex flex-col gap-0.5 bg-fd-card text-sm border rounded-lg p-2"
    >
      <a
        data-active="false"
        href="#"
        className="relative flex flex-row items-center gap-2 rounded-lg p-2 text-start text-fd-muted-foreground wrap-anywhere hover:bg-fd-accent/50 hover:text-fd-accent-foreground/80 data-[active=true]:bg-fd-primary/10 data-[active=true]:text-fd-primary"
      >
        Guides
        <ChevronDown className="lucide-chevron-down ms-auto size-4 -rotate-90" />
      </a>
      <a
        data-active="true"
        href="#"
        className="relative flex flex-row items-center gap-2 rounded-lg p-2 text-start text-fd-muted-foreground wrap-anywhere hover:bg-fd-accent/50 hover:text-fd-accent-foreground/80 data-[active=true]:bg-fd-primary/10 data-[active=true]:text-fd-primary"
      >
        Commands
        <ChevronDown className="lucide-chevron-down ms-auto size-4" />
      </a>
      <div className="relative flex flex-col gap-0.5 ps-3">
        <a
          data-active="true"
          href="#"
          className="relative flex flex-row items-center gap-2 rounded-lg p-2 text-start text-fd-muted-foreground wrap-anywhere hover:bg-fd-accent/50 data-[active=true]:bg-fd-primary/10 data-[active=true]:text-fd-primary"
        >
          create
        </a>
        <a
          data-active="false"
          href="#"
          className="relative flex flex-row items-center gap-2 rounded-lg p-2 text-start text-fd-muted-foreground wrap-anywhere hover:bg-fd-accent/50"
        >
          start
        </a>
        <a
          data-active="false"
          href="#"
          className="relative flex flex-row items-center gap-2 rounded-lg p-2 text-start text-fd-muted-foreground wrap-anywhere hover:bg-fd-accent/50"
        >
          stop
        </a>
      </div>
    </div>
  ),
  pageheader: () => (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-1.5 text-sm text-fd-muted-foreground">
        <a className="truncate text-fd-primary font-medium" href="#">
          Guides
        </a>
      </div>
      <h1 className="text-[1.75em] font-semibold">HTTPS certificates</h1>
      <div className="flex flex-row gap-2 items-center border-b pb-6">
        <button type="button" className="not-prose inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs">
          Copy page
        </button>
        <button type="button" className="not-prose inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs">
          View options
        </button>
      </div>
    </div>
  ),
  blockquote: () => (
    <blockquote>
      <p>
        Versions prior to v0.19.0 were released without structured changelogs. See the{' '}
        <a href="https://github.com/rtCamp/Frappe-Manager/releases">GitHub Releases page</a> for
        historical notes.
      </p>
    </blockquote>
  ),
  listmarkers: () => (
    <>
      <ul>
        <li>
          <strong>Maintenance mode on, nothing holding it.</strong> Fix also reloads the web
          process, so the site comes back within seconds:
          <ul>
            <li>
              prod: <code>fmx shell BENCH -c &apos;...set-config -g maintenance_mode 0&apos;</code>
            </li>
            <li>
              dev: <code>fmx shell BENCH -c &apos;...restart frappe-bench-dev&apos;</code>
            </li>
          </ul>
        </li>
      </ul>
      <ol>
        <li>
          On the old host, take a full dump: <code>bench backup --with-files</code>, then copy the
          backup directory to the new host.
        </li>
        <li>
          On the new host, create a bench with the same name and apps, matching the environment
          too.
        </li>
      </ol>
    </>
  ),
  search: () => (
    <div className="flex flex-col gap-3">
      <button
        type="button"
        data-search-full=""
        className="inline-flex items-center gap-2 rounded-lg border bg-fd-secondary/50 p-1.5 ps-2 text-sm text-fd-muted-foreground transition-colors hover:bg-fd-accent"
      >
        <Search className="size-4" />
        Search
        <div className="ms-auto inline-flex gap-0.5">
          <kbd className="rounded-md border bg-fd-background px-1.5">⌘</kbd>
          <kbd className="rounded-md border bg-fd-background px-1.5">K</kbd>
        </div>
      </button>
      <div
        id="fd-search-dialog-content"
        style={{ position: 'static', width: '100%', maxWidth: 420, margin: 0, transform: 'none' }}
        className="rounded-xl border bg-fd-popover text-fd-popover-foreground overflow-hidden"
      >
        <div className="flex flex-row items-center gap-2 p-3 border-b">
          <Search className="size-4 text-fd-muted-foreground" />
          <span className="flex-1 text-fd-muted-foreground text-sm">ssl renew</span>
        </div>
        <div id="fd-search-list" className="w-full flex flex-col p-1">
          <div role="option" aria-selected="true" className="relative shrink-0 px-2.5 py-2 text-sm rounded-lg">
            <div className="font-medium text-fd-primary">fmx ssl renew</div>
            <div className="text-fd-muted-foreground text-xs">Renew a certificate before it expires</div>
          </div>
          <div role="option" aria-selected="false" className="relative shrink-0 px-2.5 py-2 text-sm rounded-lg">
            <div className="font-medium">fmx ssl add</div>
            <div className="text-fd-muted-foreground text-xs">Request a new certificate for a domain</div>
          </div>
        </div>
      </div>
    </div>
  ),
  mermaid: () => (
    <Mermaid
      chart={
        '%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 220, "nodeSpacing": 20, "rankSpacing": 40}, "themeVariables": {"fontSize": "14px"}}}%%\nflowchart LR\n    F([fetch image pair]) --> PRE["boot check"]\n    PRE --> MAINT["maintenance page"]\n    MAINT --> DRAIN[drain workers]'
      }
    />
  ),
  hr: () => (
    <>
      <p>Set via a one-line edit to the TOML file, or any CLI flag below.</p>
      <hr />
      <p>Change via the same flag, re-applied with the bench stopped.</p>
    </>
  ),
};

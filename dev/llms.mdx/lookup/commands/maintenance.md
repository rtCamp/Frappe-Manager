# fmx maintenance (/lookup/commands/maintenance)

Put a bench's domains, aliases included, behind a maintenance page

## Usage [#usage]

```console
$ fmx maintenance COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx maintenance enable`](#fmx-maintenance-enable) | Put a bench's domains, aliases included, behind a maintenance page. Confirms before taking the domains down; a non-interactive run (no terminal attached, e.g. a script) refuses with "Cannot prompt in non-interactive mode" unless --yes is passed. |
| [`fmx maintenance disable`](#fmx-maintenance-disable) | Take the addressed domains out of maintenance and serve them again |
| [`fmx maintenance status`](#fmx-maintenance-status) | Report maintenance state per domain, with the bypass URL |

## `fmx maintenance enable` [#fmx-maintenance-enable]

### Usage [#usage_1]

```console
$ fmx maintenance enable BENCH(/SITE) [OPTIONS]
```

Put a bench's domains, aliases included, behind a maintenance page. Confirms before taking the domains down; a non-interactive run (no terminal attached, e.g. a script) refuses with "Cannot prompt in non-interactive mode" unless --yes is passed.

fmx maintenance enable BENCH covers every hostname the bench serves. fmx maintenance enable BENCH/SITE covers that one site's own name and its aliases, leaving the bench's other sites serving: the page is written per domain in the shared proxy, so one site can be down while its neighbours are up.

Enabling prints a secret bypass URL: open it once and a cookie lets you through to the real site for a day while everyone else gets the page (visit /fm-bypass/off to drop it sooner).

Each enable rewrites the settings from the flags you pass, so repeat the ones you still want; only the bypass token carries over, unless you ask for --rotate-token.

### Examples [#examples]

#### Put a bench into maintenance [#put-a-bench-into-maintenance]

```bash
fmx maintenance enable mybench
```

#### Put one site of a multi-site bench into maintenance [#put-one-site-of-a-multi-site-bench-into-maintenance]

```bash
fmx maintenance enable mybench/shop.example.com
```

#### Let the office and a payment webhook through [#let-the-office-and-a-payment-webhook-through]

```bash
fmx maintenance enable mybench --allow-ip 203.0.113.7 \
    --allow-path '/api/method/payment_webhook*'
```

#### Say when you will be back [#say-when-you-will-be-back]

```bash
fmx maintenance enable mybench --message 'Back at 17:00 UTC' --retry-after 1800
```

### Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one site's hostnames only.
</Arg>
</ArgList>

### Options [#options]

<OptionList>
<Option flag="--response-code" placeholder="CODE" default="503">
HTTP status code served while maintenance is on (400-599).
</Option>

<Option flag="--retry-after" placeholder="SECONDS" default="300">
Retry-After header; 0 omits it.
</Option>

<Option flag="--allow-ip" placeholder="IP">
Client IP that reaches the real site (repeatable; single addresses, no CIDR). Behind a CDN see fmx services trusted-proxies.
</Option>

<Option flag="--allow-path" placeholder="ROUTE">
Request path served the real site, e.g. /api/method/ping (repeatable). Exact match; append * for a prefix.
</Option>

<Option flag="--message" placeholder="TEXT">
Text shown on fmx's built-in maintenance page.
</Option>

<Option flag="--page" placeholder="PATH">
HTML file served as the page, instead of --message. A bench's configs/maintenance.html is used automatically.
</Option>

<Option flag="--rotate-token" default="false">
Mint a fresh bypass token, invalidating every bypass URL and cookie already handed out once fmx confirms the proxy is serving it (up to 10s); past that it warns instead of claiming the old one is gone.
</Option>

<Option flag="-y, --yes" default="false">
Serve the maintenance page without asking for confirmation.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## `fmx maintenance disable` [#fmx-maintenance-disable]

### Usage [#usage_2]

```console
$ fmx maintenance disable BENCH(/SITE) [OPTIONS]
```

Take the addressed domains out of maintenance and serve them again

A bare bench name covers every domain it serves; BENCH/SITE covers that one site's own name and its aliases, leaving the bench's other sites as they are.

### Examples [#examples_1]

#### Bring the bench back [#bring-the-bench-back]

```bash
fmx maintenance disable mybench
```

#### Bring one site back, leaving the bench's others in maintenance [#bring-one-site-back-leaving-the-benchs-others-in-maintenance]

```bash
fmx maintenance disable mybench/shop.example.com
```

### Arguments [#arguments_1]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one site's hostnames only. A bare bench name covers every domain it serves.
</Arg>
</ArgList>

### Options [#options_1]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## `fmx maintenance status` [#fmx-maintenance-status]

### Usage [#usage_3]

```console
$ fmx maintenance status BENCH(/SITE) [OPTIONS]
```

Report maintenance state per domain, with the bypass URL

Writes nothing. Without a bench, lists every domain currently in maintenance across every bench.

### Examples [#examples_2]

#### Check one bench [#check-one-bench]

Reports fmx's own nginx-level maintenance page only -- what 'fmx maintenance enable' writes -- never Frappe's own maintenance_mode flag, which fmx switch/restart/update set independently during a deploy window. A bench can read 'off' here while a visitor is served Frappe's maintenance page right now, or 'on' here while Frappe's own flag has never been touched; check fmx info's leftovers section for the Frappe-side flag.

```bash
fmx maintenance status mybench
```

#### Check one site's hostnames only [#check-one-sites-hostnames-only]

Narrows to shop.example.com's own domains and aliases, leaving every other site on the bench out of the report -- for a bench with more than one site when only one needs checking.

```bash
fmx maintenance status mybench/shop.example.com
```

#### See every domain in maintenance, across every bench [#see-every-domain-in-maintenance-across-every-bench]

Host-wide, grouped by bench: every domain fmx itself is currently serving its own maintenance page for. Same gap as the single-bench form -- it never looks at Frappe's maintenance_mode, so a bench mid-deploy can show up here as entirely 'off' while its site answers Frappe's own maintenance page instead.

```bash
fmx maintenance status
```

### Arguments [#arguments_2]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one site's hostnames only. Omit it to list every domain in maintenance, across every bench.
</Arg>
</ArgList>

### Options [#options_2]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>
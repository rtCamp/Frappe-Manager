# fmx auth (/lookup/commands/auth)

Put an HTTP basic auth prompt in front of a bench: the site, the admin tools, or both

## Usage [#usage]

```console
$ fmx auth COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx auth enable`](#fmx-auth-enable) | Put an HTTP basic auth prompt in front of a bench: the site, the admin tools, or both. Basic auth sends credentials base64-encoded over plain HTTP, not encrypted, so a surface with no TLS certificate is refused unless --insecure is passed -- every bench a plain 'fmx create' makes serves a '.localhost' hostname with no certificate, so a default dev bench hits this refusal. |
| [`fmx auth disable`](#fmx-auth-disable) | Stop a surface asking for a password, keeping the credentials for later |
| [`fmx auth status`](#fmx-auth-status) | Report which surfaces are protected, with the credentials and allow lists while a surface is protected |

## `fmx auth enable` [#fmx-auth-enable]

### Usage [#usage_1]

```console
$ fmx auth enable BENCH(/SITE) [OPTIONS]
```

Put an HTTP basic auth prompt in front of a bench: the site, the admin tools, or both. Basic auth sends credentials base64-encoded over plain HTTP, not encrypted, so a surface with no TLS certificate is refused unless --insecure is passed -- every bench a plain 'fmx create' makes serves a '.localhost' hostname with no certificate, so a default dev bench hits this refusal.

--web and --tools select which surfaces this acts on, and naming one says nothing about the other: 'fmx auth enable BENCH --web' leaves the admin tools exactly as they were. Naming neither acts on both. Credentials and allow lists are kept when a surface goes off, so re-enabling asks for nothing.

BENCH/SITE protects the web surface of one site, with credentials of its own, and leaves the bench's other sites serving as before. A site with no auth of its own follows the bench, so 'fmx auth enable BENCH' still covers every site. --tools takes no site part: one Adminer and one Mailpit serve the whole bench, on every hostname it has.

The certificate checked is the one for the hostname you named.

### Examples [#examples]

#### Password-protect the whole bench [#password-protect-the-whole-bench]

Both surfaces prompt: frappe and socketio, and /adminer/ and /mailpit/. Prints the credentials.

```bash
fmx auth enable mybench
```

#### Protect the site, leaving the admin tools as they are [#protect-the-site-leaving-the-admin-tools-as-they-are]

Naming a surface acts on that surface only; the other keeps whatever state it had.

```bash
fmx auth enable mybench --web
```

#### Protect one site of a bench [#protect-one-site-of-a-bench]

That site's hostnames prompt with credentials of its own; the bench's other sites keep serving exactly as before. A site with no auth of its own follows the bench, so 'fmx auth enable mybench --web' still covers every site.

```bash
fmx auth enable mybench/shop.example.com --web
```

#### Set your own credentials [#set-your-own-credentials]

Reads the password from stdin, so it never lands in the shell history.

```bash
fmx auth enable mybench --user alice --password -
```

#### Let a webhook through [#let-a-webhook-through]

Exempt paths replace the stored list; omitting the flag keeps it.

```bash
fmx auth enable mybench --web --allow-path /api/method/payment_webhook
```

### Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one of its sites. Without a site part the whole bench is addressed: every site that has no auth of its own follows it.
</Arg>
</ArgList>

### Options [#options]

<OptionList>
<Option flag="--web" default="false">
Act on the web surface: frappe and socketio.
</Option>

<Option flag="--tools" default="false">
Act on the admin tools surface: /adminer/ and /mailpit/. Bench-wide, so it takes no site part.
</Option>

<Option flag="--user" placeholder="TEXT">
Basic auth username for the surface you named: --web's, --tools's, or that one site's. Naming neither surface sets one credential for both. Left unset, the first enable mints a random username and prints it; a later enable keeps whatever is stored.
</Option>

<Option flag="--password" placeholder="TEXT">
Basic auth password. Pass - to read it from stdin, keeping it out of the shell history. A random one is minted on the first enable.
</Option>

<Option flag="--rotate" default="false">
Replace the password with a fresh random one, invalidating browser sessions that cached the old one.
</Option>

<Option flag="--allow-ip" placeholder="IP[/CIDR]">
Skips the prompt (repeatable; replaces the stored list). Behind a CDN this needs the edge trusted, see fmx services trusted-proxies.
</Option>

<Option flag="--allow-path" placeholder="ROUTE">
Absolute path prefix served without a prompt, e.g. /api/method/payment_webhook (repeatable; replaces the stored list). Web surface only.
</Option>

<Option flag="--clear-exemptions" default="false">
Empty both allow lists. Applied before any --allow-ip/--allow-path in the same call.
</Option>

<Option flag="--insecure" default="false">
Protect the web surface on a bench without TLS anyway, and silence the same warning on the tools surface.
</Option>
</OptionList>

## `fmx auth disable` [#fmx-auth-disable]

### Usage [#usage_2]

```console
$ fmx auth disable BENCH(/SITE) [OPTIONS]
```

Stop a surface asking for a password, keeping the credentials for later

--web and --tools select which surfaces this acts on, and naming one says nothing about the other: 'fmx auth disable BENCH --web' leaves the admin tools prompting. Naming neither acts on both.

Credentials and allow lists are kept, so 'fmx auth enable' afterwards asks for nothing.

### Examples [#examples_1]

#### Stop asking for a password anywhere on the bench [#stop-asking-for-a-password-anywhere-on-the-bench]

Both surfaces stop prompting. The credentials stay stored and apply again on the next enable.

```bash
fmx auth disable mybench
```

#### Open the site, keeping the admin tools protected [#open-the-site-keeping-the-admin-tools-protected]

Naming a surface acts on that surface only; the other keeps whatever state it had.

```bash
fmx auth disable mybench --web
```

#### Stop one site prompting [#stop-one-site-prompting]

```bash
fmx auth disable mybench/shop.example.com
```

### Arguments [#arguments_1]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one of its sites. Without a site part the whole bench is addressed: every site that has no auth of its own follows it.
</Arg>
</ArgList>

### Options [#options_1]

<OptionList>
<Option flag="--web" default="false">
Act on the web surface: frappe and socketio.
</Option>

<Option flag="--tools" default="false">
Act on the admin tools surface: /adminer/ and /mailpit/. Bench-wide, so it takes no site part.
</Option>
</OptionList>

## `fmx auth status` [#fmx-auth-status]

### Usage [#usage_3]

```console
$ fmx auth status BENCH(/SITE) [OPTIONS]
```

Report which surfaces are protected, with the credentials and allow lists while a surface is protected

Writes nothing. A site with no auth of its own follows the bench, and is reported as inherited.

### Examples [#examples_2]

#### Show which surfaces of a bench ask for a password [#show-which-surfaces-of-a-bench-ask-for-a-password]

```bash
fmx auth status mybench
```

#### Show one site's own auth [#show-one-sites-own-auth]

A site with no auth of its own reports the bench's, and says so.

```bash
fmx auth status mybench/shop.example.com
```

### Arguments [#arguments_2]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE for one of its sites. Without a site part the whole bench is addressed: every site that has no auth of its own follows it.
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
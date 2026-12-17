# fmx tools (/lookup/commands/tools)

Manage a bench's admin tools

## Usage [#usage]

```console
$ fmx tools COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx tools enable`](#fmx-tools-enable) | Start the admin tools (Adminer at /adminer, Mailpit at /mailpit), or route a site to them |
| [`fmx tools disable`](#fmx-tools-disable) | Stop the admin tools (Adminer at /adminer, Mailpit at /mailpit), or unroute a site from them |
| [`fmx tools status`](#fmx-tools-status) | Report whether admin tools are configured, whether they are enabled, and which sites route to them |

## `fmx tools enable` [#fmx-tools-enable]

### Usage [#usage_1]

```console
$ fmx tools enable BENCH(/SITE|all) [OPTIONS]
```

Start the admin tools (Adminer at /adminer, Mailpit at /mailpit), or route a site to them

BENCH starts the one container pair the bench has, seeding its compose file on first use; this only routes, so protecting what it starts is a separate 'fmx auth enable BENCH --tools' call. BENCH/SITE only adds the routes for that site's hostnames, leaving the containers as they were; BENCH/all restores the routes for every site the bench serves.

### Examples [#examples]

#### Start the admin tools containers for a bench [#start-the-admin-tools-containers-for-a-bench]

Seeds the compose file on first use; routing only, it does not protect the tools.

```bash
fmx tools enable mybench
```

#### Read back the URL instead of curling it blind [#read-back-the-url-instead-of-curling-it-blind]

Reports the services the compose file actually defines and the adminer/mailpit URLs on the bench's resolved domain, so there is no need to curl it to find out they are up.

```bash
fmx tools enable mybench --json
```

#### Also make Mailpit the bench's default outgoing mail server [#also-make-mailpit-the-benchs-default-outgoing-mail-server]

```bash
fmx tools enable mybench --mailpit-as-default-mail-server
```

#### Route one site's hostnames to the already-running tools [#route-one-sites-hostnames-to-the-already-running-tools]

The bench's other sites and their existing routes are untouched.

```bash
fmx tools enable mybench/site1.localhost
```

#### Route one site's mail to Mailpit, leaving the rest on their real mail server [#route-one-sites-mail-to-mailpit-leaving-the-rest-on-their-real-mail-server]

Writes the mail keys into that site's own site_config.json, which wins over the bench-wide config.

```bash
fmx tools enable mybench/site1.localhost --mailpit-as-default-mail-server
```

#### Restore every opted-out site's route at once [#restore-every-opted-out-sites-route-at-once]

Fans the route out over every site the bench serves; the containers were already running.

```bash
fmx tools enable mybench/all
```

### Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE|all)">
Bench, BENCH/SITE for one of its sites, or BENCH/all for every site it serves.
</Arg>
</ArgList>

### Options [#options]

<OptionList>
<Option flag="--mailpit-as-default-mail-server" default="false">
Route outgoing mail to Mailpit: on BENCH for every site the bench holds (via common_site_config), on BENCH/SITE for that one site only (via its site_config.json). Applies when the site has no default outgoing Email Account configured in Frappe.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## `fmx tools disable` [#fmx-tools-disable]

### Usage [#usage_2]

```console
$ fmx tools disable BENCH(/SITE|all) [OPTIONS]
```

Stop the admin tools (Adminer at /adminer, Mailpit at /mailpit), or unroute a site from them

BENCH stops the one container pair the bench has. BENCH/SITE only drops the routes for that site's hostnames, leaving the tools running for the bench's other sites; BENCH/all drops every site's route without stopping the containers.

### Examples [#examples_1]

#### Stop the admin tools containers for a bench [#stop-the-admin-tools-containers-for-a-bench]

```bash
fmx tools disable mybench
```

#### Read back which services the compose file actually defined, as data [#read-back-which-services-the-compose-file-actually-defined-as-data]

The containers are stopped, not removed -- 'docker compose stop' leaves them; restart with a bare 'fmx tools enable BENCH'.

```bash
fmx tools disable mybench --json
```

#### Unroute one site, leaving the containers running for the rest [#unroute-one-site-leaving-the-containers-running-for-the-rest]

```bash
fmx tools disable mybench/site1.localhost
```

#### Unroute every site the bench serves [#unroute-every-site-the-bench-serves]

The Adminer and Mailpit containers keep running; stop them with a bare 'fmx tools disable BENCH'.

```bash
fmx tools disable mybench/all
```

### Arguments [#arguments_1]

<ArgList>
<Arg name="BENCH(/SITE|all)">
Bench, BENCH/SITE for one of its sites, or BENCH/all for every site it serves.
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

## `fmx tools status` [#fmx-tools-status]

### Usage [#usage_3]

```console
$ fmx tools status BENCH [OPTIONS]
```

Report whether admin tools are configured, whether they are enabled, and which sites route to them

### Examples [#examples_2]

#### Show admin tools state for a bench [#show-admin-tools-state-for-a-bench]

Whether Mailpit and the database console are configured and enabled on this bench, and which sites they are routed to.

```bash
fmx tools status mybench
```

#### Read one site's own route, not the bench headline [#read-one-sites-own-route-not-the-bench-headline]

The headline answers for the bench as a whole (containers configured and enabled); whether one particular site is actually routed to them is its own row, and status takes a bench, never a site, the way 'fmx tools enable BENCH/SITE' does.

```bash
fmx tools status mybench --json --fields sites
```

### Arguments [#arguments_2]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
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
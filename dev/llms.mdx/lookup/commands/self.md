# fmx self (/lookup/commands/self)

Manage the fmx installation itself: upgrade it, pull images, stop everything, print its agent skill, uninstall

## Usage [#usage]

```console
$ fmx self COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx self upgrade`](#fmx-self-upgrade) | Upgrade fmx to the latest release published on PyPI |
| [`fmx self update-images`](#fmx-self-update-images) | Pull the docker images fmx's stack runs on |
| [`fmx self stop`](#fmx-self-stop) | Stop every bench on this host, then the global services (nginx-proxy, mariadb) |
| [`fmx self skill`](#fmx-self-skill) | Print fmx's agent skill as a single markdown file, frontmatter included |
| [`fmx self uninstall`](#fmx-self-uninstall) | Remove everything fmx put on this host: benches, shared services, its own files, and its dev CA |

## `fmx self upgrade` [#fmx-self-upgrade]

### Usage [#usage_1]

```console
$ fmx self upgrade [OPTIONS]
```

Upgrade fmx to the latest release published on PyPI

An install already ahead of PyPI, such as a dev or pre-release build, is reported as up to date and left alone: fmx is never downgraded under benches whose on-disk state a newer fmx wrote.

### Examples [#examples]

#### Upgrade fmx to the latest release [#upgrade-fmx-to-the-latest-release]

```bash
fmx self upgrade
```

#### Upgrade without the confirmation prompt [#upgrade-without-the-confirmation-prompt]

```bash
fmx self upgrade --yes
```

### Options [#options]

<OptionList>
<Option flag="-y, --yes" default="false">
Upgrade without asking for confirmation.
</Option>
</OptionList>

## `fmx self update-images` [#fmx-self-update-images]

### Usage [#usage_2]

```console
$ fmx self update-images [OPTIONS]
```

Pull the docker images fmx's stack runs on

Replaces your local fmx images with the published ones, including any you built or loaded yourself.

Running containers keep the image they started with until they are recreated.

Which tags get pulled is fixed by the installed fmx version, so a newer stack starts with fmx self upgrade.

fmx republishes a release's image tags when their base picks up fixes, and a pull is skipped while the tag is already on disk, so --check is how a host learns it is behind.

### Examples [#examples_1]

#### Pull the images fmx's stack runs on [#pull-the-images-fmxs-stack-runs-on]

Pulls the tags this installed fmx version pins. A running container keeps the image it started with, so nothing in flight changes until it is recreated: 'fmx restart mybench --recreate'.

```bash
fmx self update-images
```

#### Ask whether this host is behind, and pull nothing [#ask-whether-this-host-is-behind-and-pull-nothing]

fmx republishes a release's tags when their base picks up fixes, and a pull is skipped while the tag is already on disk, so this is how a host learns an image moved under it.

```bash
fmx self update-images --check
```

### Options [#options_1]

<OptionList>
<Option flag="--check" default="false">
Report which images have moved in the registry and pull nothing.
</Option>
</OptionList>

## `fmx self stop` [#fmx-self-stop]

### Usage [#usage_3]

```console
$ fmx self stop [OPTIONS]
```

Stop every bench on this host, then the global services (nginx-proxy, mariadb)

Nothing fmx manages is left running unless you narrow the blast radius with --benches-only or --global-only.

A bench that fails to stop does not abort the run: the remaining benches and the global services are still stopped, and fmx ends by naming what is still up and exiting non-zero.

### Examples [#examples_2]

#### Stop everything [#stop-everything]

Every bench on the host stops, then nginx-proxy and mariadb stop behind them: nginx-proxy is the one shared front door for every bench, so every site on this host goes unreachable the moment it does, not just the bench whose containers happened to still be up. There is no --yes gate before any of this -- narrow it with --global-only or --benches-only below if 'everything' is wider than you meant.

```bash
fmx self stop
```

#### Stop the global services, leave the benches up [#stop-the-global-services-leave-the-benches-up]

Bench containers are left running, but nginx-proxy is what fronts every one of them, so every site on the host still goes unreachable -- this flag narrows WHICH containers stop, not how many sites feel it. mariadb stops too, so a bench using fmx's own database loses it under a proxy that is also down.

```bash
fmx self stop --global-only
```

#### Stop the benches, leave the global services up [#stop-the-benches-leave-the-global-services-up]

Every bench container stops but nginx-proxy and mariadb are left running, so nginx-proxy keeps answering with nothing behind it to proxy to. Use this before a change to the benches themselves that should not also take down a global service change in progress.

```bash
fmx self stop --benches-only
```

### Options [#options_2]

<OptionList>
<Option flag="--global-only" default="false">
Stop the global services only, leaving every bench running.
</Option>

<Option flag="--benches-only" default="false">
Stop every bench only, leaving the global services running.
</Option>
</OptionList>

## `fmx self skill` [#fmx-self-skill]

### Usage [#usage_4]

```console
$ fmx self skill
```

Print fmx's agent skill as a single markdown file, frontmatter included

Pipe it straight into a skill directory your coding agent reads, such as .claude/skills/fmx/SKILL.md: the YAML frontmatter at the top is part of the contract, not a preamble to strip, and a harness that never sees it will not load the file.

### Examples [#examples_3]

#### Copy fmx's agent skill into a Claude Code project [#copy-fmxs-agent-skill-into-a-claude-code-project]

Any coding agent reads the file for how to address a bench, read --json output and avoid the traps that act on the wrong site. Works the same for any other skill-reading harness: change the destination path.

```bash
fmx self skill > .claude/skills/fmx/SKILL.md
```

## `fmx self uninstall` [#fmx-self-uninstall]

### Usage [#usage_5]

```console
$ fmx self uninstall [OPTIONS]
```

Remove everything fmx put on this host: benches, shared services, its own files, and its dev CA

This destroys every bench and every database in fmx's own mariadb and postgres, with no undo and no backup taken. A schema on a database server fmx does not own is never touched, and neither is any data outside the four tiers below.

What each --only tier owns, by where the state actually lives (paths below assume fmx's default home; FRAPPE_MANAGER_HOME moves all of it, and the plan always prints resolved paths):
- benches   ~/frappe/benches/&lt;bench>, its containers, network and volumes
- services  ~/frappe/services, the shared db/proxy containers and volumes
- host      the rest of ~/frappe, ~/.cache/fm, and every image fmx pulled or built
- trust     fmx's dev root CA, in the OS and browser trust stores

So 'host' is fmx's own files (fm_config.toml, logs, locks, backups) plus the cache directory outside ~/frappe that a hand-rolled cleanup always misses, and its images, which belong to the machine rather than to any one bench. And 'trust' is the tier that outlives 'rm -rf ~/frappe': a root CA whose private key sat in a deleted directory stays trusted by your browser forever. That tier is also why this command needs neither docker nor a config fmx can still parse.

'services' removes the shared frontend/backend networks too, but only once nothing is still plugged into them: a bench not also being torn down in the same run keeps its containers on them, so the plan lists those networks as kept and names the bench. Run '--only benches' first (or '--only benches --only services' together) to take the networks down with it.

Plan-first: every object in scope is listed with its size before anything happens, then one typed confirmation covers all of it, and --dry-run stops after the plan. Everything fmx made is included by default, its images with it; --keep-images and --keep-backups opt back out. The image set is read from fmx's own compose templates and from the containers being removed, not guessed from a name, so mariadb, redis, nginx-proxy, mailpit, adminer and postgres go too -- except any image some other container on this host still runs, which is kept and named in the plan.

fmx's own package is not uninstalled here: the command to do that is printed at the end, because a running process cannot reliably delete the environment it is executing from.

### Examples [#examples_4]

#### See everything that would be removed, change nothing [#see-everything-that-would-be-removed-change-nothing]

The plan names every bench, container, network, volume, path, image and trust store, with sizes. Read it before running the real thing.

```bash
fmx self uninstall --dry-run
```

#### Remove every trace of fmx from this host [#remove-every-trace-of-fmx-from-this-host]

Prints the same plan, then asks for the word 'uninstall' typed back.

```bash
fmx self uninstall
```

#### Start over with a clean slate, keep the host set up [#start-over-with-a-clean-slate-keep-the-host-set-up]

Destroys every bench and its databases; the shared services, fmx's config and its images stay, so the next 'fmx create' does not re-pull or re-provision anything.

```bash
fmx self uninstall --only benches
```

#### Remove fmx but keep the images for a reinstall [#remove-fmx-but-keep-the-images-for-a-reinstall]

Keeps fmx's images and the stock mariadb/postgres/redis/proxy set, so reinstalling costs no pull, and the backups directory survives to be restored into the new install.

```bash
fmx self uninstall --keep-images --keep-backups
```

#### Untrust the dev CA on a host where ~/frappe was already deleted by hand [#untrust-the-dev-ca-on-a-host-where-frappe-was-already-deleted-by-hand]

A root CA outlives the directory its key lived in: deleting ~/frappe leaves your browsers and keychain trusting a CA nobody controls any more. Needs neither docker nor a readable fmx config.

```bash
fmx self uninstall --only trust
```

### Options [#options_3]

<OptionList>
<Option flag="--only" placeholder="[benches|services|host|trust]">
Act on these tiers only (repeatable): benches, services, host, trust. Default: all four.
</Option>

<Option flag="--keep-images" default="false">
Leave every docker image fmx pulled or built on disk (fmx's own and the stock mariadb/postgres/redis/nginx-proxy/mailpit/adminer set).
</Option>

<Option flag="--keep-backups" default="false">
Leave the backups directory in fmx's home (~/frappe/backups by default) on disk.
</Option>

<Option flag="-y, --yes" default="false">
Uninstall without asking, including the typed confirmation.
</Option>

<Option flag="--dry-run" default="false">
Print the plan and exit without removing anything; never prompts.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>
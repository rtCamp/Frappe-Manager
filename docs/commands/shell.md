# `fmx shell`

Open a shell in one of a bench's containers, or run a command in it.

A command can come from -c, from the arguments after --, or from stdin when stdin is not a terminal, and its exit code becomes fmx's. --bench-console works on the frappe service only: interactively it is bench console, and with -c or piped input it runs Python with frappe already initialised and connected.

fmx shell BENCH/SITE exports FRAPPE_SITE, so every bare bench command in that shell acts on the site you named. A plain fmx shell BENCH exports nothing and leaves them on the bench's own default_site, which on a bench serving several sites is whichever one bench use last wrote. Name the site when it matters: bench migrate is not a command to aim by guesswork.

**Usage**:

```console
$ fmx shell BENCH(/SITE) [OPTIONS]
```

**Arguments**:

* `BENCH(/SITE)`: Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.

**Options**:

* `--command TEXT`: Run this command and exit.  [default: -c]
* `--user TEXT`: User inside the container. Defaults to frappe on the frappe service, and is ignored with --run.
* `--service TEXT`: Container to enter.  [default: frappe]
* `--shell-path TEXT`: Shell to spawn. Defaults to /bin/bash, or sh on images without bash.
* `--run`: Use a throwaway 'docker compose run --rm' container instead of the bench's.  [default: false]
* `--ssh-agent`: Forward this machine's ssh agent into the shell, so git over SSH works inside it. Implies --run.  [default: false]
* `--bench-console`: Enter the Frappe context on the frappe service: bench console interactively, Python from -c or stdin.  [default: false]

## Examples

### Open a shell in the bench

```bash
fmx shell mybench
```

### Run one command

Everything after -- is joined into one command line and run through the container's shell.

```bash
fmx shell mybench -- bench migrate
```

### Run a command against one site of a multi-site bench

Exports FRAPPE_SITE=shop.example.com, so the bare bench command targets that site instead of whichever one bench use last wrote.

```bash
fmx shell mybench/shop.example.com -- bench migrate
```

### Pipe a script in

stdin is read as a shell script whenever it is not a terminal.

```bash
fmx shell mybench <<'EOF'
bench build --app frappe
bench clear-cache
EOF
```

### Work in the Frappe context

An IPython console with frappe initialised. With -c or piped input it runs Python instead.

```bash
fmx shell mybench --bench-console
```

### Use a throwaway container

--run goes through 'docker compose run --rm' rather than the bench's own container.

```bash
fmx shell mybench --run -- bench migrate
```

### Use your own ssh keys inside the bench

Forwards the agent already running on your machine for the length of this shell, so git over SSH works without a key ever entering the container. Implies --run.

```bash
fmx shell mybench --ssh-agent
```

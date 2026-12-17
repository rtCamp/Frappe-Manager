# fmx shell (/lookup/commands/shell)

## Usage [#usage]

```console
$ fmx shell BENCH(/SITE) [OPTIONS]
```

Open a shell in one of a bench's containers, or run a command in it

A command can come from -c, from the arguments after --, or from stdin when stdin is not a terminal, and its exit code becomes fmx's. --bench-console works on the frappe service only: interactively it is bench console, and with -c or piped input it runs Python with frappe already initialised and connected.

fmx shell BENCH/SITE exports FRAPPE_SITE, so every bare bench command in that shell acts on the site you named. A plain fmx shell BENCH exports nothing and leaves them on the bench's own default_site, which on a bench serving several sites is whichever one bench use last wrote. Name the site when it matters: bench migrate is not a command to aim by guesswork.

## Examples [#examples]

### Open a shell in the bench [#open-a-shell-in-the-bench]

```bash
fmx shell mybench
```

### Run one command [#run-one-command]

Everything after -- is joined into one command line and run through the container's shell.

```bash
fmx shell mybench -- bench migrate
```

### Run a command against one site of a multi-site bench [#run-a-command-against-one-site-of-a-multi-site-bench]

Exports FRAPPE_SITE=shop.example.com, so the bare bench command targets that site instead of whichever one bench use last wrote.

```bash
fmx shell mybench/shop.example.com -- bench migrate
```

### Pipe a script in [#pipe-a-script-in]

stdin is read as a shell script whenever it is not a terminal.

```bash
fmx shell mybench <<'EOF'
bench build --app frappe
bench clear-cache
EOF
```

### Work in the Frappe context [#work-in-the-frappe-context]

An IPython console with frappe connected to the site you named. With -c or piped input it runs Python instead. A bare 'mybench --bench-console' uses the bench's default site.

```bash
fmx shell mybench/shop.example.com --bench-console
```

### Use a throwaway container [#use-a-throwaway-container]

--run goes through 'docker compose run --rm' rather than the bench's own container.

```bash
fmx shell mybench --run -- bench migrate
```

### Use your own ssh keys inside the bench [#use-your-own-ssh-keys-inside-the-bench]

Forwards the agent already running on your machine for the length of this shell, so git over SSH works without a key ever entering the container. Implies --run.

```bash
fmx shell mybench --ssh-agent
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--command" placeholder="TEXT" default="-c">
Run this command and exit.
</Option>

<Option flag="--user" placeholder="TEXT">
User inside the container. Defaults to frappe on the frappe service, and is ignored with --run.
</Option>

<Option flag="--service" placeholder="SERVICE" default="frappe">
Container to enter.
</Option>

<Option flag="--shell-path" placeholder="PATH">
Shell to spawn. Defaults to /bin/bash, or sh on images without bash.
</Option>

<Option flag="--run" default="false">
Use a throwaway 'docker compose run --rm' container instead of the bench's.
</Option>

<Option flag="--ssh-agent" default="false">
Forward this machine's ssh agent into the shell, so git over SSH works inside it. Implies --run.
</Option>

<Option flag="--bench-console" default="false">
Enter the Frappe context on the frappe service: bench console interactively, Python from -c or stdin. Connects to the site in BENCH/SITE, else the bench's default site.
</Option>
</OptionList>
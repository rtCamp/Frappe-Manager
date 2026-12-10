# fmx compose (/lookup/commands/compose)

## Usage [#usage]

```console
$ fmx compose BENCH
```

Run docker compose against a bench with all of its compose files already wired up.

Everything after the bench name is handed to docker compose untouched, so any subcommand and flag it accepts works here.

Put '--' in the bench position to pick the bench interactively instead of naming it: fmx compose -- ps. This is also the only way to hand docker compose a flag fmx would otherwise claim for itself, such as --help.

docker compose runs with the bench directory as its working directory, so a relative path in the arguments resolves there and not against the directory you called fmx from.

## Examples [#examples]

### Show the bench's containers [#show-the-benchs-containers]

```bash
fmx compose mybench ps
```

### Pick the bench interactively [#pick-the-bench-interactively]

A bare '--' in the bench position means: pick from the benches you have (the current directory's bench wins) and pass everything after it to docker compose.

```bash
fmx compose -- ps
```

### Follow the frappe logs [#follow-the-frappe-logs]

```bash
fmx compose mybench logs -f frappe
```

### Open a shell in a container [#open-a-shell-in-a-container]

```bash
fmx compose mybench exec frappe bash
```

### Restart one service [#restart-one-service]

```bash
fmx compose mybench restart frappe
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have; 'fmx compose -- ARGS' also picks, passing ARGS to docker compose.
</Arg>
</ArgList>
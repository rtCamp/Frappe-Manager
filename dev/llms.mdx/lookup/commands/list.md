# fmx list (/lookup/commands/list)

## Usage [#usage]

```console
$ fmx list [OPTIONS]
```

List all benches with status, runtime, installed apps and deploy state

A bench whose config will not load is reported as a warning and left out of the listing; every other bench still lists. --json includes it instead, as a row carrying the error.

## Examples [#examples]

### List every bench [#list-every-bench]

```bash
fmx list
```

### Copy or pipe bench paths [#copy-or-pipe-bench-paths]

```bash
fmx list --paths
```

### Script over the inventory [#script-over-the-inventory]

fmx list --json | jq -r '.result[] | select(.status == "active") | .name'

```bash
fmx list --json
```

## Options [#options]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>

<Option flag="-p, --paths" default="false">
Print plain 'name  path' lines instead of cards, so paths survive copying and piping.
</Option>
</OptionList>
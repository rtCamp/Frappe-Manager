# fmx info (/lookup/commands/info)

## Usage [#usage]

```console
$ fmx info BENCH [OPTIONS]
```

Show a bench's URL, credentials, apps, deploy history and live service state

Every secret on the card is printed in cleartext: the administrator password, the site database password, and the basic auth password while a surface is protected. The shared mariadb root credentials moved to fmx services info.

## Examples [#examples]

### Show everything about a bench [#show-everything-about-a-bench]

```bash
fmx info mybench
```

### Read one fact out of it [#read-one-fact-out-of-it]

fmx info mybench --json | jq -r '.result.url'

```bash
fmx info mybench --json
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>

<Option flag="--check-registry" default="false">
Ask the registry whether a newer image was published, instead of reporting what was last seen.
</Option>
</OptionList>
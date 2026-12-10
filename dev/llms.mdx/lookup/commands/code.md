# fmx code (/lookup/commands/code)

## Usage [#usage]

```console
$ fmx code BENCH [OPTIONS]
```

Write fmx's VSCode devcontainer config into the bench's container, then launch VSCode and attach to it.

Writing is the durable half and always happens: the metadata covers extensions, the user VSCode runs as, and editor settings, and VSCode applies it however you connect. Needs the bench up; --force-start starts it.

Attaching launches VSCode on THIS machine, so it needs the 'code' CLI on PATH. Without it fmx prepares the bench and tells you how to connect from another one -- Remote-SSH to this host, then 'Dev Containers: Attach to Running Container' -- which is the normal way to use a bench on a server. --no-attach asks for that explicitly.

--debugger writes the debug configuration and installs ruff. An image-mode bench has no mounted workspace, so both live inside that container only and are lost on the next deploy or switch.

## Examples [#examples]

### Open the bench in VSCode [#open-the-bench-in-vscode]

Always rewrites the frappe container's devcontainer.metadata label first; on the first 'code' run for a bench, or any later run whose --user or --extension differ from last time, that write recreates the running frappe container before VSCode attaches -- this is not a read-only peek.

```bash
fmx code mybench
```

### Open it with the Frappe debug config [#open-it-with-the-frappe-debug-config]

Writes .vscode/tasks.json, launch.json and settings.json into the bench's workspace (into the container instead for an image-mode bench, lost at the next deploy or switch). An existing file with different content is overwritten, with a timestamped backup made first -- your own debug config does not survive this unmodified.

```bash
fmx code mybench --debugger
```

### Add your own extension [#add-your-own-extension]

An extension list that differs from last time triggers the same label rewrite as the bare call, so adding one extension still recreates the frappe container once.

```bash
fmx code mybench -e vscodevim.vim
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--user" placeholder="TEXT" default="frappe">
User VSCode connects as inside the container.
</Option>

<Option flag="-e, --extension" placeholder="TEXT" default="['ms-python.debugpy', 'rioj7.command-variable', 'ms-python.python', 'charliermarsh.ruff', 'dbaeumer.vscode-eslint', 'esbenp.prettier-vscode']">
Extra VSCode extension to install alongside fmx's defaults, e.g. ms-python.python (repeatable).
</Option>

<Option flag="-f, --force-start" default="false">
Start the bench first if it is not running.
</Option>

<Option flag="-d, --debugger" default="false">
Write the Frappe debug launch config and install ruff in the container. Workspace directories only.
</Option>

<Option flag="-w, --work-dir" placeholder="PATH" default="/workspace/frappe-bench">
Directory VSCode opens inside the container.
</Option>

<Option flag="--attach/--no-attach" default="true">
Launch VSCode on THIS machine and attach it to the bench's container. --no-attach prepares the bench and stops, which is what a server wants: connect later with Remote-SSH plus 'Dev Containers: Attach to Running Container'. Without the flag fmx attaches when the 'code' CLI is available and prepares-and-explains when it is not.
</Option>
</OptionList>
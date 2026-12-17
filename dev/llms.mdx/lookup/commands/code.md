# fmx code (/lookup/commands/code)

## Usage [#usage]

```console
$ fmx code BENCH [OPTIONS]
```

Write fmx's devcontainer config for VSCode and Zed into the bench, then launch an editor and attach it

Writing is the durable half and always happens: the metadata label covers extensions, the user VSCode runs as, and editor settings, and a .devcontainer/devcontainer.json plus two marker labels let 'zed --dev-container' find this bench's running container instead of building one. Needs the bench up; --force-start starts it.

Attaching launches the editor on THIS machine. Without the CLI it needs, fmx prepares the bench and tells you how to connect from another one -- for VSCode, Remote-SSH to this host then 'Dev Containers: Attach to Running Container', which is the normal way to use a bench on a server. Zed has no such path: it refuses a dev container from a remote project, so --editor zed only works where Docker itself runs.

--debugger writes the debug configuration and installs ruff. An image-mode bench has no mounted workspace, so both live inside that container only and are lost on the next deploy or switch, and the Zed half is skipped entirely because there is no host folder to open.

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

<Option flag="--editor" placeholder="[vscode|zed|none]">
Which editor to launch on THIS machine: vscode, zed, or none. Left unset fmx launches VSCode when the 'code' CLI is on PATH and otherwise prepares the bench and tells you how to connect from another machine. 'none' asks for that explicitly, which is what a server wants. 'zed' needs the 'zed' CLI here and a bench whose workspace is on this host: Zed cannot open a container over SSH.
</Option>
</OptionList>
# Debugging a bench (/tasks/debugging-a-bench)

```bash
fmx code mybench --debugger
```

VS Code opens attached to the bench's frappe container, on the mounted workspace, with fmx's extension set installed and a `fm-frappe-debug` launch config ready to step into framework code. Drop `--debugger` for a plain attach with no debug config:

```bash
fmx code mybench
```

If the bench is stopped, start it first:

```bash
fmx code mybench --force-start --debugger   # -f -d also works
```

## How to tell it worked [#how-to-tell-it-worked]

VS Code opens a window titled for the container, on `/workspace/frappe-bench` by default. With `--debugger`, `.vscode/launch.json`, `tasks.json` and `settings.json` exist in the work directory, and the Run and Debug panel lists **fm-frappe-debug**, **Debug Specific Queue**, and **Debug specific fuction**. Launching **fm-frappe-debug** stops supervisord's web process, starts `bench serve` under debugpy instead, and a breakpoint set in Frappe's own source (not just app code) is hit.

## Before you start [#before-you-start]

- VS Code with the **Dev Containers** extension.
- The bench must be running, unless you pass `--force-start`.
- The `code` CLI on `PATH`, if you want fmx to launch VS Code itself. Without it fmx still prepares everything (devcontainer metadata, `.vscode` configs); see [Connecting without the `code` CLI](#connecting-without-the-code-cli).

<Callout type="warn" title="Image-mode benches">
An `image` bench has no live-mounted workspace: edits made through `fmx code`, including the `--debugger` `.vscode` files and the `ruff` install, live only in that container and are lost on the next `fmx switch`. `fmx code` warns when you do this. Use it to reproduce and observe, not to ship a fix.
</Callout>

## Adding extensions [#adding-extensions]

fmx always installs its own set: debugpy, command-variable, Python, Ruff, ESLint and Prettier. `-e`/`--extension` **adds** to that set and is repeatable:

```bash
fmx code mybench -e ms-toolsai.jupyter -e vscodevim.vim
```

The set, and the connecting user, are stored as a `devcontainer.metadata` label on the frappe service. Changing either, including the first `fmx code` run for a bench, rewrites the label and **recreates the running frappe container** so VS Code picks it up: a visible interruption on a loaded bench. Running `fmx code` again with the same values touches nothing.

## Connecting without the `code` CLI [#connecting-without-the-code-cli]

Preparing the bench and writing the devcontainer metadata (and, with `--debugger`, the launch configs) always happens, with no need for the `code` CLI at all. Attaching VS Code on your own machine is the one step that needs it.

```bash
fmx code mybench --editor none
```

Without `code` on `PATH`, or with `--editor none`, fmx prepares the bench and prints how to finish the connection instead of attaching: open VS Code on another machine, Remote-SSH to this host, run "Dev Containers: Attach to Running Container", and pick the bench's frappe container. This is the normal path for a bench on a server, where nobody runs VS Code on the host itself.

| Option | What it does |
| --- | --- |
| `--editor` unset (default) | Launch VS Code on this machine once the bench is prepared, if `code` is on `PATH`. Falls back to the connect-from-another-machine instructions if it is not. |
| `--editor vscode` | The same, asked for explicitly. |
| `--editor zed` | Launch Zed on this machine with `zed --dev-container`; see [Opening the bench in Zed](#opening-the-bench-in-zed). |
| `--editor none` | Prepare the bench and stop there, even if an editor is available. |
| `--user` | User VS Code connects as inside the container. Defaults to `frappe`. |
| `--work-dir` / `-w` | Directory VS Code opens. Defaults to `/workspace/frappe-bench`. |

## Opening the bench in Zed [#opening-the-bench-in-zed]

Every `fmx code` run also writes `.devcontainer/devcontainer.json` into the bench workspace and puts two marker labels on the frappe service. Zed 1.31 and later filter running containers on exactly those labels, so it attaches to the bench's own container instead of building one beside it:

```bash
fmx code mybench --editor zed
```

Zed refuses to open a dev container from a project that is already remote, so this only works where Docker itself runs: asked for over SSH, fmx says so and prepares the bench instead of launching. An image-mode bench has no host folder to open, so it gets the VS Code half only. Zed's own Python and Ruff support is built in; the extension list fmx ships is VS Code's and is not translated.

### Debugging in Zed [#debugging-in-zed]

`fmx code mybench --editor zed --debugger` writes `.zed/debug.json`, so the Run and Debug list in Zed is fmx's own, not an import. A run that does not name Zed writes the `.vscode` set only: `.zed/debug.json` takes precedence over `.vscode/launch.json` for every Zed session, so fmx does not put one on a bench nobody opens in Zed. Nothing is removed either way, so asking for each editor in turn leaves a bench carrying both. **fm-frappe-debug** carries the port stop as its `build` step, since Zed has no `preLaunchTask`, so starting it stops the supervised web server first exactly as in VS Code.

Two entries differ, because both VS Code versions prompt for text through an extension Zed does not have. The single "Debug Specific Queue" becomes three fixed entries (**Debug default queue worker**, **short**, **long**) and "Debug specific function" becomes **Debug the selected function**, which runs whatever is selected in the editor, so you select `myapp.tasks.rebuild` and launch. The `Frappe: web + worker` compound is not written at all: Zed has no compounds.

Zed reads `.vscode/launch.json` only when no `.zed/debug.json` exists, so until you ask for `--editor zed --debugger` a Zed session falls back to the VS Code configurations, minus the port stop that `preLaunchTask` carries there.

## Ending a debug session [#ending-a-debug-session]

Launching **fm-frappe-debug** runs a `preLaunchTask` (`fm-kill-port`) that stops the supervised web server first, since the debug session binds the same port 80 it holds:

```bash
fmx stop frappe && sleep 2
```

When you end the debug session, the supervised web server **stays stopped**. Bring it back:

```bash
fmx shell mybench -c "fmx start frappe"
```

This talks to supervisord inside the container over a Unix socket, so it cycles the one process rather than the whole bench.

## If something goes wrong [#if-something-goes-wrong]

- **`--debugger` did nothing**: it needs a workspace `--work-dir`; pointed elsewhere, fmx warns and skips the setup.
- **Changed `-e` or `--user` and the bench container restarted unexpectedly**: expected. Any change to the extension set or connecting user rewrites the devcontainer label and recreates the frappe container.
- **Debug session ended but the site is unreachable**: the web process is still stopped from the `preLaunchTask`; run `fmx shell mybench -c "fmx start frappe"`.
- **No editor window opened**: the CLI it needs is not on `PATH`, or `--editor none` was passed. Follow the printed instructions, or put `code`/`zed` on `PATH` and re-run.

## Mechanism [#mechanism]

The devcontainer label carries two things the editor reads on every attach: `forwardPorts: [80]`, so a bench on a remote host answers at `localhost` on the laptop that attached, with no `ssh -L` to arrange; and a `postAttachCommand` that checks `ruff` is present in the bench virtualenv and installs it if not, so the linter the settings name is there without fmx running a `pip install` on its own schedule. A `.vscode` file whose content already matches what fmx would write is left alone; only a real change is backed up, stamped to the second.
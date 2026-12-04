<div align="center">

# Frappe Manager

### Run Frappe benches on Docker: one command to create one, one to ship it.

`fmx` gives every Frappe bench its own containers, database, workers and web server, then takes it from a local `.localhost` URL to an HTTPS production deploy without you writing a compose file.

[![PyPI](https://img.shields.io/pypi/v/frappe-manager?style=flat-square&color=ff6e42&label=pypi)](https://pypi.org/project/frappe-manager/) [![Python](https://img.shields.io/badge/python-3.13%20%7C%203.14-blue?style=flat-square)](https://www.python.org/downloads/) [![Tests](https://img.shields.io/github/actions/workflow/status/rtCamp/Frappe-Manager/pytest.yml?style=flat-square&label=tests)](../../actions/workflows/pytest.yml) [![License](https://img.shields.io/badge/license-MIT-yellow?style=flat-square)](https://opensource.org/licenses/MIT)

[**Documentation**](https://opensource.rtcamp.com/Frappe-Manager/dev/) · [Install](https://opensource.rtcamp.com/Frappe-Manager/dev/start/install-fmx/) · [First bench](https://opensource.rtcamp.com/Frappe-Manager/dev/start/first-bench/) · [Commands](https://opensource.rtcamp.com/Frappe-Manager/dev/lookup/commands/) · [Troubleshooting](https://opensource.rtcamp.com/Frappe-Manager/dev/troubleshoot/)

<br>

<video src="https://github.com/user-attachments/assets/bd526761-38db-4954-a9c3-f2f452de0bda" poster="docs/assets/fm-tour-poster.jpg" controls muted playsinline width="860"></video>

<sub>27 seconds on a server: <code>fmx bake</code> builds an image, <code>fmx create</code> runs a production bench on it, <code>fmx ssl add</code> puts it on HTTPS, <code>fmx switch</code> deploys the next image and <code>--previous</code> takes it back.</sub>

</div>

## Try it

```bash
# installs fmx, and Docker too if this machine has none
curl -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash

fmx create mybench --apps erpnext
```

The bench answers at `http://mybench.localhost` and fmx prints the administrator password when it finishes. A bare name becomes a `.localhost` domain, so there is nothing to add to `/etc/hosts`.

Already have Docker?

```bash
# install it (pipx works the same: pipx install --python 3.13 frappe-manager)
uv tool install --python 3.13 frappe-manager

# or run it once, installing nothing
uvx --python 3.13 --from frappe-manager fmx --help

# straight from source, add @develop or @v1.0.0 to pin
uv tool install --python 3.13 git+https://github.com/rtCamp/Frappe-Manager
```

[Installing fmx](https://opensource.rtcamp.com/Frappe-Manager/dev/start/install-fmx/) covers pip, WSL 2, dev builds and upgrades.

> [!IMPORTANT]
> The CLI installs under two names, `fmx` and `fm`, which run the same program. Write `fmx` in scripts and cron jobs. `fm` still works but prints a deprecation warning on every run and will be withdrawn in a later release, because macOS 27 ships Apple's own `/usr/bin/fm`.

## Then what

| You want to | Start here |
|---|---|
| Put a bench on a server with a real domain | [Deploying your first bench to a server](https://opensource.rtcamp.com/Frappe-Manager/dev/start/deploy-to-a-server/) |
| Do one specific thing: add an app, issue a certificate, attach an external database, roll back a release | [Guides](https://opensource.rtcamp.com/Frappe-Manager/dev/tasks/) |
| Fix what you are seeing right now | [When something is broken](https://opensource.rtcamp.com/Frappe-Manager/dev/troubleshoot/) |
| Understand the model behind the commands | [How fmx works](https://opensource.rtcamp.com/Frappe-Manager/dev/understand/) |
| Look up a command, a flag or a config key | [Reference](https://opensource.rtcamp.com/Frappe-Manager/dev/lookup/) |

Docs are versioned: [`/latest/`](https://opensource.rtcamp.com/Frappe-Manager/latest/) matches the release on PyPI, [`/dev/`](https://opensource.rtcamp.com/Frappe-Manager/dev/) matches `develop`.

## What makes it different

**Many benches, one host.** Each owns its containers, apps and database; they share one database server and one proxy instead of each carrying its own.

**The runtime is a choice, not a default.** A `mount` bench runs editable code on disk. An `image` bench runs a built image, which is what makes `fmx switch` and a one-flag rollback possible.

**Production is a command, not a runbook.** `fmx ssl add` issues and installs a Let's Encrypt certificate; `fmx switch` deploys with a rolling web swap and refuses to leave a half-migrated site behind.

**It answers as data.** `fmx --help --json` publishes the whole CLI, commands return a stable JSON envelope, and `fmx self skill` prints a skill file that teaches an AI agent the address grammar and the traps.

## Contributing and support

- [Report a bug or request a feature](../../issues)
- [Ask a question in Discussions](../../discussions)

Working on `fmx` itself: clone the repo, `uv sync`, run the CLI with `uv run fmx`. `just test` runs the suite, `just docs-next-dev` serves the documentation locally, and `just` lists every recipe.

## Credits and license

Built on the official [Frappe Docker](https://github.com/frappe/frappe_docker) images, and maintained by [rtCamp](https://rtcamp.com/).

MIT, see [LICENSE](LICENSE).

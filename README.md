<div align="center">

# Frappe Manager

### Run Frappe benches on Docker: one command to create one, one to ship it.

`fmx` gives every Frappe bench its own containers, database, workers and web server, then takes it from a local `.localhost` URL to an HTTPS production deploy without you writing a compose file.

[![PyPI](https://img.shields.io/pypi/v/frappe-manager?style=flat-square&color=ff6e42&label=pypi)](https://pypi.org/project/frappe-manager/) [![Python](https://img.shields.io/badge/python-3.13%20%7C%203.14-blue?style=flat-square)](https://www.python.org/downloads/) [![Tests](https://img.shields.io/github/actions/workflow/status/rtCamp/Frappe-Manager/pytest.yml?style=flat-square&label=tests)](../../actions/workflows/pytest.yml) [![License](https://img.shields.io/badge/license-MIT-yellow?style=flat-square)](https://opensource.org/licenses/MIT)

[**Documentation**](https://opensource.rtcamp.com/Frappe-Manager/latest/) · [Guides](https://opensource.rtcamp.com/Frappe-Manager/latest/tasks/) · [Reference](https://opensource.rtcamp.com/Frappe-Manager/latest/lookup/) · [Changelog](https://opensource.rtcamp.com/Frappe-Manager/latest/changelog/) · [Discussions](../../discussions)

<br>

<video src="https://github.com/user-attachments/assets/7d39ca32-bf89-4b5d-b1ea-c1337578aae7" controls muted playsinline width="860"></video>

<sub>42 seconds on a server, recorded live: <code>fmx bake</code> builds an image, <code>fmx create</code> runs a production bench and two more sites on it, <code>fmx ssl add</code> puts all three on HTTPS, <code>fmx switch</code> deploys the next image and <code>--previous</code> takes it back.</sub>

</div>

## Try it

```bash
# installs fmx only; -y accepts the plan (a pipe has no terminal to confirm with)
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --yes

fmx create shop/erp.localhost --apps erpnext
```

The bench answers at `http://erp.localhost` and fmx prints the administrator password when it finishes. `.localhost` names resolve on their own, so there is nothing to add to `/etc/hosts`.

Already have Docker?

```bash
# install it (pipx works the same: pipx install --python 3.14 frappe-manager)
uv tool install --python 3.14 frappe-manager

# or run it once, installing nothing
uvx --python 3.14 --from frappe-manager fmx --help

# straight from source, add @develop or @v1.0.0 to pin
uv tool install --python 3.14 git+https://github.com/rtCamp/Frappe-Manager
```

[Installing fmx](https://opensource.rtcamp.com/Frappe-Manager/latest/start/install-fmx/) covers pip, WSL 2, dev builds and upgrades.

> [!IMPORTANT]
> The CLI installs under two names, `fmx` and `fm`, which run the same program. Write `fmx` in scripts and cron jobs. `fm` still works but prints a deprecation warning on every run and will be withdrawn in a later release, because macOS 27 ships Apple's own `/usr/bin/fm`.

---

## Then what

<table>
<tr>
<td width="50%" valign="top">

<h4><a href="https://opensource.rtcamp.com/Frappe-Manager/latest/start/deploy-to-a-server/">Put it on a server</a></h4>
One domain, HTTPS, immutable deploys. The tutorial above, written down.

</td>
<td width="50%" valign="top">

<h4><a href="https://opensource.rtcamp.com/Frappe-Manager/latest/tasks/">Do one specific thing</a></h4>
Add an app, issue a certificate, attach an external database, roll back a release.

</td>
</tr>
<tr>
<td width="50%" valign="top">

<h4><a href="https://opensource.rtcamp.com/Frappe-Manager/latest/troubleshoot/">Something is broken</a></h4>
Symptom first: find what you are seeing, then the fix.

</td>
<td width="50%" valign="top">

<h4><a href="https://opensource.rtcamp.com/Frappe-Manager/latest/understand/">How fmx works</a></h4>
The model behind the commands: runtimes, environments, deploys.

</td>
</tr>
</table>

Every command, flag and config key lives in the [reference](https://opensource.rtcamp.com/Frappe-Manager/latest/lookup/), generated from the live CLI. Docs are versioned: [`/latest/`](https://opensource.rtcamp.com/Frappe-Manager/latest/) matches the release on PyPI, [`/dev/`](https://opensource.rtcamp.com/Frappe-Manager/dev/) matches `main`.

---

## Why fmx

<table>
<tr>
<td width="50%" valign="top">

**Many benches, one host**

Each owns its containers, apps and database. They share one database server and one proxy instead of each carrying its own.

</td>
<td width="50%" valign="top">

**The runtime is a choice**

A `mount` bench runs editable code on disk. An `image` bench runs a built image, which is what makes `fmx switch` and a one-flag rollback possible.

</td>
</tr>
<tr>
<td width="50%" valign="top">

**Production is a command**

`fmx ssl add` issues and installs a Let's Encrypt certificate. `fmx switch` deploys with a rolling web swap and refuses to leave a half-migrated site behind.

</td>
<td width="50%" valign="top">

**It answers as data**

`fmx --help --json` publishes the whole CLI, commands return a stable JSON envelope, and `fmx self skill` teaches an AI agent the address grammar and the traps.

</td>
</tr>
</table>

---

<details>
<summary><b>Contributing, support and license</b></summary>

<br>

[Report a bug or request a feature](../../issues) · [Ask a question in Discussions](../../discussions)

Working on `fmx` itself: clone the repo, `uv sync`, run the CLI with `uv run fmx`. `just test` runs the suite, `just docs-next-dev` serves the documentation locally, and `just` lists every recipe.

Built on the official [Frappe Docker](https://github.com/frappe/frappe_docker) images, and maintained by [rtCamp](https://rtcamp.com/). MIT, see [LICENSE](LICENSE).

</details>

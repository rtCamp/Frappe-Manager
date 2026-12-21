# Frappe Manager (/)

fmx runs Frappe and ERPNext benches on Docker. A bench is one Frappe installation with its own apps, database and sites: `fmx create` builds one, starts it, and prints the URL and the login. The same tool then takes that bench to a server, gives it a real domain with a Let's Encrypt certificate, and ships it as an image you can roll back.

It is for Frappe developers who would otherwise hand-roll the same stack themselves: a bench directory, MariaDB, Redis, a supervisor config, an nginx vhost, and a pile of shell aliases. You bring Docker; fmx owns the rest, and every bench on a machine shares one database server and one proxy instead of each carrying its own.

## Where does it run? [#where-does-it-run]

<Cards>
<Card title="Put a bench on a server" href="/start/deploy-to-a-server">
A domain, HTTPS, deploys you can roll back.
</Card>

<Card title="Run a bench on your machine" href="/start/first-bench">
A local bench to develop against, on `.localhost`, nothing to configure.
</Card>
</Cards>

## Install fmx [#install-fmx]

One command installs fmx. It does not install Docker: on a machine without one it names your options and stops. Add `--with-docker` and it installs one for you, Docker Desktop on macOS and Docker Engine on Ubuntu.

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash
fmx create shop/erp.localhost --apps erpnext
```

Prefer your own Python tooling? Install it with `uv`:

```bash
uv tool install --python 3.14 frappe-manager
```

Or run it once, installing nothing:

```bash
uvx --python 3.14 --from frappe-manager fmx --help
```

Both need Docker already present; [Installing fmx with uv, pipx or pip](/tasks/installing-fmx-with-uv-pipx-or-pip) has the rest.

## Where to go next [#where-to-go-next]

<Cards>
<Card title="Install fmx and create your first bench" href="/start">
From a bare machine to the Frappe desk in your browser, in two short pages.
</Card>

<Card title="Do one specific thing" href="/tasks">
Add an app, issue a certificate, roll back a release, on a bench you already have.
</Card>

<Card title="Something is broken" href="/troubleshoot">
Symptom first: the site won't load, a create failed, an upgrade refuses to run.
</Card>

<Card title="How fmx works" href="/understand">
The model behind the commands: runtimes, environments, what a bench actually is.
</Card>

<Card title="Look up a command or a config key" href="/lookup">
Every flag, every config key, every default.
</Card>
</Cards>
# Guides (/tasks)

One page per job.

## On your machine [#on-your-machine]

<Cards>
<Card title="Installing an app" href="/tasks/installing-an-app">
Add a Frappe app to a bench, at create time or later, into one site, every site, or none yet.
</Card>

<Card title="Changing an app's version" href="/tasks/changing-an-apps-version">
Move an app already installed on a bench to a different branch, tag, or commit.
</Card>

<Card title="Changing a bench's Python or Node version" href="/tasks/changing-python-or-node-version">
Move a running bench's virtual environment to a specific Python or Node version, or rebuild a broken one.
</Card>

<Card title="Debugging a bench in VS Code" href="/tasks/debugging-a-bench-in-vs-code">
Attach VS Code to a bench's running container and step into Frappe's own framework code.
</Card>

<Card title="Reading a site's outgoing mail" href="/tasks/reading-a-sites-outgoing-mail">
Catch every email a bench's sites try to send, in Mailpit, without a real mail server.
</Card>

<Card title="Browsing a site's database" href="/tasks/browsing-a-sites-database">
Open Adminer, a full SQL browser for every site database on a bench, path-routed under the bench's own URL.
</Card>

<Card title="Issuing a local development certificate" href="/tasks/issue-a-local-development-certificate">
Get a locally-trusted HTTPS certificate for a bench, with no internet, public DNS, or open port.
</Card>
</Cards>

## Running a server [#running-a-server]

<Cards>
<Card title="Pointing a domain at a bench" href="/tasks/point-a-domain-at-a-bench">
Point a real domain at a bench, or add more domains to one that already has a name.
</Card>

<Card title="Exposing a local bench temporarily" href="/tasks/expose-a-local-bench-temporarily">
Tunnel a local bench to a public URL for webhooks, mobile testing, or an OAuth redirect that won't accept localhost.
</Card>

<Card title="Password-protecting a bench" href="/tasks/password-protect-a-bench">
Put an HTTP basic auth prompt in front of a bench's site, its admin tools, or both.
</Card>

<Card title="Running fmx behind a proxy or CDN" href="/tasks/run-fmx-behind-a-proxy-or-cdn">
Tell fmx that something else already terminates TLS in front of it, whether that front is on the same machine or an edge like Cloudflare.
</Card>

<Card title="Issuing a certificate" href="/tasks/issue-https-certificate">
Issue a Let's Encrypt certificate for a bench domain and serve it over HTTPS.
</Card>

<Card title="Installing a certificate you already hold" href="/tasks/install-a-certificate-you-already-hold">
Import a certificate and key you already have for a bench domain, no ACME challenge involved.
</Card>

<Card title="Issuing a certificate when port 80 is closed" href="/tasks/issue-certificate-when-port-80-is-closed">
Issue a certificate through a Cloudflare DNS-01 challenge instead of HTTP-01, and cover a wildcard domain.
</Card>

<Card title="Keeping certificates renewed" href="/tasks/keep-certificates-renewed">
Set up the cron job that renews every certificate on a host before it expires.
</Card>

<Card title="Securing a domain for a container that isn't a bench" href="/tasks/secure-a-domain-for-a-non-bench-container">
Terminate TLS through fmx's own proxy for a Docker project that fmx did not create.
</Card>

<Card title="Backing up and restoring site data" href="/tasks/back-up-and-restore-site-data">
Dump a site's database and files with bench, and bring a dump back with bench restore.
</Card>

<Card title="Moving a bench to another host" href="/tasks/move-a-bench-to-another-host">
Move a bench's data to a new server: a backup, a copy, and a restore, the same as moving any Frappe site.
</Card>

<Card title="Attaching an external database" href="/tasks/attach-an-external-database">
Point a new bench at a MariaDB or Postgres server you run instead of fmx's own container.
</Card>

<Card title="Customizing the bench's nginx" href="/tasks/customize-bench-nginx">
Add your own nginx directives, server blocks, or take over a whole domain, without fmx's own render overwriting what you wrote.
</Card>

<Card title="Monitoring with New Relic" href="/tasks/monitor-with-new-relic">
Report a production bench's web process to New Relic APM.
</Card>
</Cards>

## Shipping a release [#shipping-a-release]

<Cards>
<Card title="Building an image" href="/tasks/build-an-image">
Build a deployable image pair from a bench's apps, or standalone, with fmx bake.
</Card>

<Card title="Deploying an image" href="/tasks/deploy-an-image">
Put a baked image onto a running image-runtime bench with fmx switch.
</Card>

<Card title="Rolling back a release" href="/tasks/roll-back-a-release">
Get a bench back to its previous release, code only or code and database together, with fmx switch.
</Card>

<Card title="Running scripts around a deploy" href="/tasks/run-scripts-around-a-deploy">
Fire your own scripts before and after migrate, before and after the swap, and once at the very end of every fmx switch.
</Card>

<Card title="Pruning old releases" href="/tasks/prune-old-releases">
Trim a bench's release history, and the images and DB dumps behind it, down to the N most recent with fmx prune.
</Card>

<Card title="Moving an image to another host" href="/tasks/move-an-image-to-another-host">
Get a baked image pair onto the daemon that will run it: via a registry, or airgapped with docker save/load.
</Card>

<Card title="Running a deploy from CI" href="/tasks/deploy-from-ci">
Bake and push an image from a CI runner, then switch to it over SSH on the host that owns the bench.
</Card>
</Cards>

## Installing and inheriting [#installing-and-inheriting]

<Cards>
<Card title="Installing fmx with uv, pipx, or pip" href="/tasks/installing-fmx-with-uv-pipx-or-pip">
Install fmx straight from PyPI when Docker is already set up, or pull a development branch instead of the latest release.
</Card>

<Card title="Running fmx on Windows" href="/tasks/run-fmx-on-windows">
Install and run fmx inside WSL 2, with Docker Desktop's WSL backend.
</Card>

<Card title="Taking over a host you didn't build" href="/tasks/taking-over-a-host">
First fmx commands to run on a host someone else set up: what's running, whose it is, and what's safe to touch.
</Card>

<Card title="Upgrading fmx with benches already running" href="/tasks/upgrade-fmx">
Three commands, run in order, bring the CLI, the shared services and every bench up to the same version.
</Card>
</Cards>
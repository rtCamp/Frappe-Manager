# fmx create (/lookup/commands/create)

## Usage [#usage]

```console
$ fmx create BENCH(/SITE) [OPTIONS]
```

Create a new bench, or add a site to one that already exists

fmx create shop makes the bench shop serving the site shop.localhost. fmx create shop/b.example.com adds b.example.com to the bench shop, leaving the sites already there untouched, and --bench-only makes an empty bench with no site at all. A bench name is just a name: it does not have to be a domain, and the site it serves is a separate thing from it. A site added to an existing bench starts with frappe alone, even where the bench's other apps are already cloned: install them on it with fmx apps add.

Which half of the address a flag acts on is written on its help panel: Bench Options apply either way, Site Options describe the site being created and are refused when there is no site to apply them to.

Image runtime (--runtime image) refuses --apps, --python, --node and developer mode, which the image already carries.

--db-file loads a SQL dump over the new site's empty schema instead of leaving it empty; see fmx update --db-file for the same restore against a site that already exists.

## Examples [#examples]

### Create a bench with Frappe only [#create-a-bench-with-frappe-only]

```bash
fmx create mybench
```

### Add a site to a bench that already exists [#add-a-site-to-a-bench-that-already-exists]

The bench and its other sites are untouched; only b.example.com is created.

```bash
fmx create mybench/b.example.com
```

### Add apps, pinned to a branch or not [#add-apps-pinned-to-a-branch-or-not]

```bash
fmx create mybench --apps erpnext:version-16 --apps hrms
```

### Create a production bench [#create-a-production-bench]

```bash
fmx create mybench -e prod --apps erpnext
```

### Run a pre-built app image [#run-a-pre-built-app-image]

--app-image is the image the containers run; fmx switch moves the bench to later images from there. Its companion is read from the image's own fm.nginx.image label, or named with --nginx-image.

```bash
fmx create mybench --runtime image --app-image ghcr.io/acme/mybench:v15-20260822
```

### Take apps from a baked image instead of cloning them [#take-apps-from-a-baked-image-instead-of-cloning-them]

Copies that image's apps, env and built assets onto the host once, skipping clone and install. The bench still boots on the default base image unless --app-image says otherwise.

```bash
fmx create mybench --apps-from ghcr.io/acme/mybench:v15-20260822
```

### Create a bench on an external database [#create-a-bench-on-an-external-database]

Pass --db-admin-user with --db-admin-password instead of --db-password to have fmx create the schema, the user and the grant.

```bash
fmx create mybench --db-host db.example.com --db-name app_prod \
    --db-password - --db-ca /etc/ssl/rds-bundle.pem
```

### Clean up automatically in CI [#clean-up-automatically-in-ci]

Pair with fmx's own global -n: fmx -n create mybench --apps erpnext --remove-on-failure removes the bench and its containers on failure instead of leaving them, and still exits non-zero either way.

```bash
fmx create mybench --apps erpnext --remove-on-failure
```

### Restore a production dump into a new bench [#restore-a-production-dump-into-a-new-bench]

--db-file is a host path read before the restore starts, not a path inside the container; - on --encryption-key reads the dump's own key from stdin instead of the shell. A failed restore keeps the bench and its empty site, and the error prints the exact fmx update retry command.

```bash
fmx create mybench --db-file /home/frappe/dumps/shop-prod.sql.gz --encryption-key -
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)" required>
Bench to create, or BENCH/SITE to add a site to a bench that already exists. The rule is the dot: 'shop' has none, so it serves 'shop.localhost' and works out of the box, while any name containing one is taken as a domain and served as typed, resolving only where you point it.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="-e, --environment" placeholder="[prod|dev]" default="dev">
Bench environment; sets the dev-mode and restart defaults.
</Option>

<Option flag="-a, --apps" placeholder="APP:REF...">
App to install (repeatable). Frappe is always first.
</Option>

<Option flag="--developer-mode" placeholder="[enable|disable]" default="disable">
Let DocType edits write app source files. Already on for a dev-environment bench.
</Option>

<Option flag="--flow-server" placeholder="[enable|disable]" default="enable">
Run frappe's AI agent daemon (bench flow-server) under supervisor, autorestarted. Off leaves frappe's own unsupervised fork, which dies with the container and never comes back.
</Option>

<Option flag="--bench-only" default="false">
Create the bench (config, directory, workspace or image, and containers) with no site in it. 'fmx create BENCH/SITE' adds a site afterwards, into the workspace and containers already there. Every Site Option is ignored: there is no site yet for them to describe.
</Option>

<Option flag="--remove-on-failure" default="false">
On failure, skip the removal prompt and remove the bench directory and its containers, interactively or not, instead of asking (interactive) or declining and reporting (non-interactive). The command still exits non-zero either way: this cleans up, it does not turn the failure into success. Says nothing about a schema on an external database (--db-host): that is --drop-provisioned-db's decision, and unanswered it stays declined.
</Option>

<Option flag="--dry-run" default="false">
Print the bench_config.toml this invocation would write, after --config and the flags are merged, and exit without creating anything.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>

<Option flag="-t, --github-token" placeholder="TEXT">
Token for cloning private app repos.
</Option>

<Option flag="--python" placeholder="PYVER">
Python version. Auto-detected by default.
</Option>

<Option flag="--node" placeholder="NODEVER">
Node version. Auto-detected by default.
</Option>

<Option flag="--skip-version-check" default="false">
Accept a Python/Node version that does not satisfy frappe's requirement.
</Option>

<Option flag="--restart-policy" placeholder="[no|always|on-failure|unless-stopped]">
Docker restart policy. Defaults to 'no' (dev) or 'unless-stopped' (prod).
</Option>

<Option flag="--runtime" placeholder="[mount|image]">
'mount' (default) live-mounts an editable workspace; 'image' runs a pre-built app image, moved to a new image with 'fmx switch'.
</Option>

<Option flag="--app-image" placeholder="REPO[:TAG]">
The image the bench's containers run. Mount runtime: the base frappe image, with your editable workspace mounted over it. Image runtime: the pre-built app image itself, which is where the bench starts and which 'fmx switch' later moves to another image.
</Option>

<Option flag="--nginx-image" placeholder="REPO[:TAG]">
Image runtime: the companion assets image that serves this app image's static files. Recorded beside it, never worked out from its name. Omitted, fmx reads the 'fm.nginx.image' label the bake stamped on the app image.
</Option>

<Option flag="--apps-from" placeholder="REPO[:TAG]">
Mount runtime: take the apps already built inside a baked image instead of cloning and installing them. --apps, --python and --node then override what it carries. This is a one-time copy read at create, not an image the bench runs: see --app-image.
</Option>

<Option flag="--config" placeholder="PATH">
TOML base config: file path or inline. Explicit flags win; later --config wins.
</Option>

<Option flag="--redis-cache" placeholder="URL">
External redis URL for the framework cache, e.g. redis://r.example:6379/0. Independent of the queue: either side may stay on fmx's own container.
</Option>

<Option flag="--redis-queue" placeholder="URL">
External redis URL for the queue and realtime. Use a different logical index from --redis-cache: a restore mass-deletes the cache index.
</Option>

<Option flag="--admin-pass" placeholder="TEXT">
Administrator password for the site being created. A random one is minted when this is omitted, and recorded in that site's own site_config.json.
</Option>

<Option flag="--allow-domain-conflicts" default="false">
Skip the domain uniqueness check.
</Option>

<Option flag="--alias-domains" placeholder="DOMAIN...">
Extra domains THIS SITE answers on, comma-separated or repeated. They are written before the bench's nginx is first rendered, so the site answers on them from the start; on a bench that already exists, 'fmx domain add' is what adds one. Certificates come from 'fmx ssl add' either way.
</Option>

<Option flag="--db-type" placeholder="[mariadb|postgres]" default="mariadb">
Database engine for this site: mariadb or postgres. Without --db-host it is fmx's own server for that engine.
</Option>

<Option flag="--db-host" placeholder="HOST">
External database host, replacing fmx's own server for this site's engine. MySQL is not a supported backend.
</Option>

<Option flag="--db-port" placeholder="PORT" default="3306">
Port of the external database server. Defaults to the engine's own: 3306 or 5432.
</Option>

<Option flag="--db-name" placeholder="TEXT">
Schema on that server this site lives in. Required with --db-host.
</Option>

<Option flag="--db-user" placeholder="TEXT">
Login user for the schema. Defaults to the schema name, and must equal it on a v15 bench.
</Option>

<Option flag="--db-password" placeholder="TEXT">
Password of the site's database login. Pass - for stdin; omit with --db-admin-user to generate one.
</Option>

<Option flag="--db-admin-user" placeholder="TEXT">
Administrative login, used once at create time to create the schema, the site user and the grant. Never stored.
</Option>

<Option flag="--db-admin-password" placeholder="TEXT">
Password for --db-admin-user. Pass - to read it from stdin.
</Option>

<Option flag="--db-ca" placeholder="PATH">
Host path to the CA bundle signing the server certificate. Required whenever the server enforces TLS.
</Option>

<Option flag="--db-no-verify-hostname" default="false">
Check the certificate chain but not that the certificate names the host dialled. Applies to Frappe's own driver; fmx's preflight uses the mariadb client, which verifies the hostname whenever a CA is set and cannot be told not to, so a certificate that cannot name the endpoint is still refused at create time.
</Option>

<Option flag="--attach-existing-site" default="false">
The schema already holds a Frappe site: build the bench around it and write nothing to the database.
</Option>

<Option flag="--default-site" default="false">
Make this site the bench's default, the one bench commands use when none is named. A bench's FIRST site is its default already; this is for the sites added after it.
</Option>

<Option flag="--db-site" placeholder="(BENCH/)SITE">
Load another site's database over the new site once it exists, with that site's encryption key so the copied secrets stay readable. A bare name is a site of this bench; BENCH/SITE may name another bench on this host, which has to be running. Only the database moves: files, site config and hostname are the new site's. It runs as part of the create, so a load that fails fails the create and --remove-on-failure takes the site down with it. Refused with --bench-only, which creates no site to load into.
</Option>

<Option flag="--encryption-key" placeholder="TEXT">
The attached site's encryption_key, or a --db-file dump's own encryption_key, - to read from stdin. Without it Frappe mints a new one and existing encrypted secrets stop being readable.
</Option>

<Option flag="--drop-provisioned-db/--keep-provisioned-db">
Answer, without being asked, what happens to a schema and login this run created on an external database (--db-host) when the create then fails. Left unset, fmx asks interactively and refuses non-interactively rather than guessing, because dropping a schema is not something --yes is allowed to decide for you.
</Option>

<Option flag="--db-file" placeholder="PATH">
Load a SQL dump (.sql or .sql.gz) from a HOST path, not one inside the container, over the new site's empty schema and run bench migrate. Without --encryption-key the restore mints a new one, see --encryption-key for the consequence. A failed restore keeps the bench and its empty site; the error names the 'fmx update BENCH/SITE --db-file PATH' to retry.
</Option>
</OptionList>

## See also [#see-also]

- [Runtimes: mount vs image](/understand/runtimes)
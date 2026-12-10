# Runtime, deploy and backing services (/lookup/configuration/deploy)

Continuing `~/frappe/benches/<benchname>/bench_config.toml`: `runtime`, the image references, the `[build]`/`[switch]` pipeline tables, worker and job care, and the per-site database/redis/apps backing a bench.

### `runtime` [#runtime]

<PropertyMeta defaultValue="`\"mount\"`" type="`\"mount\" | \"image\"`" fileKey="`runtime`" />

Bench runtime model:

| Runtime | Behavior |
|---|---|
| `mount` | App code lives in `workspace/frappe-bench/` on the host and is live-mounted into the containers. Editable; the default for development. |
| `image` | App code is baked into an immutable image (built by `fmx bake`); the workspace holds only sites/config. Deploys happen by switching image tags. |

**Change via:** `fmx create --runtime`, at create time only. `fmx update` does not accept `--runtime`, and there is no command that changes a bench's runtime afterwards; see [Runtimes](/understand/runtimes) for what to do instead.

**See also:** [Build an image](/tasks/build-an-image)

---

### `image`, `base_image`, `apps_from` [#images]

<PropertyMeta defaultValue="`null`" type="`string | null`" />

| Key | Applies to | Meaning |
|---|---|---|
| `image` | image runtime | App image repository, the pre-built app image the bench runs. Set by `fmx create --runtime image --app-image <repo:tag>`, which persists the repo half here, and by `fmx bake --app-image`, which bakes into it. fmx manages the `:tag` separately through [`[deployments].current.app_image`](/lookup/configuration/state#deployments), rewritten by `fmx switch` on every deploy, so this key is the repo and never the running image |
| `base_image` | mount runtime | The base frappe image (`repo:tag`) the frappe/socketio/schedule/workers containers **run from**, under your editable workspace. Set by `fmx create --app-image`, and static once set: nothing rewrites it. Not the same key as [`[build].base_image`](#deploy-tables), which is what a bake builds from |
| `apps_from` | mount runtime | Provenance record: the baked image the workspace was seeded from at create (`fmx create --apps-from`). Read once at create and never again, unlike `base_image`, which the containers run from at every start |

---

### `[switch]`, `[build]` [#deploy-tables]

Every key that drives the bake/switch pipeline (`fmx bake`, `fmx switch`, `fmx prune`). For what the pipeline does with them, see [How the deploy pipeline works](/understand/deploy-pipeline).

**`[build]`** (read by `fmx bake`):

| Key | Default | Meaning |
|---|---|---|
| `source` | `"provision"` | `provision` = clone + install fresh (reproducible); `workspace` = snapshot the bench's on-disk workspace, which needs a real bench (a standalone `fmx bake` rejects it) |
| `base_image` | fmx's published base (`ghcr.io/rtcamp/frappe-manager-frappe:v<fmx version>`) | the image the runtime Dockerfile **builds from** during a bake, and the image the provisioning containers run. Set by `fmx bake --base-image`. Not the same key as the top-level [`base_image`](#images), which is what a mount bench's containers run from |
| `python_version` | the bench's create-time / auto-detected version | Python toolchain (uv) baked into the image |
| `node_version` | the bench's create-time / auto-detected version | Node toolchain (fnm) baked into the image |
| `platform` | native / auto-detected | target architecture (see [Platforms](/tasks/move-an-image-to-another-host#platforms-cpu-architectures)) |
| `include` | `[]` | extra host paths baked in (`src` or `src:dest`) |
| `push` | `false` | push the built image pair to the registry after building. `fmx bake --push` / `--no-push` overrides it either way. A bake that does not push still loads the image into the local daemon, so a same-host `fmx switch` needs no registry |

**`[switch]`** (read by `fmx switch`):

| Key | Default | Meaning |
|---|---|---|
| `migrate` | `true` | `true` / `false`: run `bench migrate` during the deploy, once per site the bench serves (there is no detect-it-for-me mode; see the note below). A stopped bench refuses a migrating switch outright, naming `fmx start` as the fix, since a schema step needs the bench it's changing to be up |
| `migrate_timeout` | `300` | seconds the one-shot migrate may run before it is killed, applied per site (`0` disables the budget) |
| `migrate_command` | (none) | custom migrate command override; run once exactly as written, since it replaces the site selector too |
| `startup_timeout` | `300` | seconds a newly started frappe container may take to answer before the deploy's health gate calls it failed; a boot budget, not a per-request timeout |
| `maintenance` | `"drain"` | `"drain"` / `"migrate"` / `"never"`: the maintenance window for schema-changing steps (migrate or `--restore-db`). See [Why there's a maintenance window at all](/understand/deploy-pipeline#why-theres-a-maintenance-window-at-all) below; `fmx switch --maintenance VALUE` overrides it for one run |
| `backup_db` | `true` | `true` / `false` / `"auto"` (dump only when a schema step runs); one dump per site, since each site has its own schema. If a dump fails for a site a migrating switch is about to touch, the switch stops before migrating or swapping, regardless of `rollback_db`, and the old image keeps serving; `backup_db = false` is the only way to migrate without a dump |
| `rollback_image` | `true` | on a failed health gate: re-pin the previous image, but only if this deploy never migrated a schema. Once a schema has moved, the bench parks instead (see [`[deployments.in_progress]`](/lookup/configuration/state#deployments)) rather than rolling back (code only, never touches the DB) |
| `rollback_db` | `false` | on failure, also restore every touched site's DB dump (requires `backup_db`). The image only rolls back once every touched site's dump has been restored; if any restore is declined or fails, the bench parks instead |
| `install_apps` | `true` | during finalize, install apps the new image carries that a site does not have yet, computed per site from its own `bench list-apps` (the image is asked directly, so it works on any switch) |
| `keep_releases` | `7` | retention used by `fmx prune` |
| `common_site_config` | (none) | keys merged into `common_site_config.json` during finalize. fmx writes one key there itself: `flow_server_manager = "supervisor"`, whenever [`flow_server`](/lookup/configuration/bench-basics#flow-server) is on, which is what stops frappe forking its own copy of the AI agent daemon. With it off the key is absent rather than `false` |
| `site_config` | (none) | keys merged into every site's `site_config.json` during finalize |
| `hooks` | (none) | switch hooks, one table per phase: `before_migrate`, `after_migrate`, `before_restart`, `after_restart`, and the terminal `after_switch`. Each runs in the container, and each has a `host.*` variant that runs on the host; see [Run scripts around a deploy](/tasks/run-scripts-around-a-deploy) |

<Callout type="info">
The key is `true` or `false`.

fmx cannot work out for you whether a given deploy needs a schema step: a DocType field change ships with no patch and no app version bump, so probing the new image for pending patches and app-version drift reports "clean" while `bench migrate` would still run `sync_schema` and alter the table.

A mode that can silently skip a schema change it could not see is worse than no mode, so it was removed rather than patched.

A bench file that still carries the removed `"auto"` value for this key fails validation. Set it to `true` or `false`.
</Callout>

<Callout type="info" title="The maintenance page is instant and verified">
Setting or clearing `maintenance_mode` reloads the bench's web process immediately rather than waiting out Frappe's own config cache, and fmx polls the site to confirm the page actually took effect before moving on. See [why there's a maintenance window at all](/understand/deploy-pipeline#why-theres-a-maintenance-window-at-all) for the full behavior, including the Frappe 16 GET-serving exception and why an operator's own `maintenance_mode` is left alone.
</Callout>

<Callout type="warn" title="A backward migrate warns before it runs">
Pointing `fmx switch` at an image whose code is OLDER than the schema a newer image already migrated (via `--previous --migrate` or an explicit older image with `--migrate`) would revert type/index changes and delete doctypes the old code doesn't know; fmx warns and asks before running it, and `--allow-backward-migrate` answers that question up front for an unattended run. See [Roll back a release](/tasks/roll-back-a-release) for the full mechanics.
</Callout>

<Callout type="info">
Registry authentication is docker's. Run `docker login` once on each machine that pushes or pulls, or add a login step in CI: `~/.docker/config.json` stores credentials per registry and supports credential helpers (osxkeychain, `pass`, `ecr-login`) that fmx cannot reach.

The registry host is already part of the [`image`](#images) ref.

The table existed until 1.0.0 and did nothing but run `docker login` for you; a bench that still carries it loads fine, and the 1.0.0 migration strips it.
</Callout>

<Callout type="info">
It never did anything: the switch pipeline runs no search-and-replace step. The model still accepts it (`extra="allow"`), so a bench that carries it loads fine and the key is named on load as unrecognised; the 1.0.0 migration strips it from the file.
</Callout>

<Callout type="warn" title="An unknown key is reported, not obeyed">
`[switch]`, `[build]`, `[workers]`, `[telemetry]`, `[database]`, `[redis]` and the nested provider tables accept keys they do not define and keep them in the file, then name them on load: `Bench '<name>': bench_config.toml has unrecognised key(s) <keys>; check for a typo, since fmx will not use them.`

A misspelled key is therefore never silently dropped, but it is also never interpreted, so the setting you meant to change stays at its default until you fix the spelling.

A bench that is behind on migrations is warned about nothing, because `fmx migrate` is about to relocate or strip those keys itself.

This is deliberate, and it is a safety property rather than laxity. Rejecting an unrecognised key would mean a bench fmx refuses to load, and `fmx list`, `fmx bake` and `fmx switch` skip the migration gate: one file carrying a key from a newer fmx, or a table a migration has not reached yet, would take `fmx list` down for every bench on the host.

`[ssl]` carries one deliberately narrow exception. Keys fmx itself used to write into a `[[ssl.certificates]]` entry (`api_token`, `api_key`, `email`, `preferred_challenge`, `status`, `cert_path`, `key_path`, `issued_date`, `last_renewal_attempt`, `toml_exclude`) are dropped on read rather than rejected, and the 1.0.0 migration removes them from the file.
</Callout>

---

### `[workers]` [#workers]

Worker care: how `fmx restart` and the `fmx switch` pipeline treat RQ workers and their in-flight jobs.

| Key | Default | Meaning |
|---|---|---|
| `drain` | `true` | drain RQ workers before cycling or stopping (fmx restart, fmx update, fmx stop, fmx apps add, fmx switch) |
| `drain_timeout` | `300` | seconds to wait for **one in-flight job**; restart, stop, update and switch abort when exceeded |
| `drain_poll` | `5` | poll interval while draining |
| `skip_stale` | `true` | skip idle workers that stop responding |
| `stale_timeout` | `15` | seconds an idle unresponsive worker may block the drain wait |
| `kill_timeout` | `15` | seconds after SIGINT before escalating to a supervisor stop (no-drain path) |
| `kill_poll` | `3.0` | poll interval during the kill wait |

Not a `[workers]` key, and not overridable per bench: the two built-in worker containers each carry their own fixed supervisor kill budget, deliberately past Frappe's own queue timeout so a merely slow job hits that timeout first rather than the restart itself.

| Worker | Supervisor `stopwaitsecs` |
|---|---|
| `short-worker` | `360` |
| `long-worker` | `1560` |

---

### `[jobs]` [#jobs]

Background job pause record: written by `fmx jobs pause`, cleared by `fmx jobs resume`.

| Key | Default | Meaning |
|---|---|---|
| `paused_at` | unset | ISO timestamp `fmx jobs pause` set; absent means fmx has not paused this bench |

---

### `[sites."<site>".database]` [#sites-database]

<PropertyMeta defaultValue="`type = \"mariadb\"`, no host (fmx's own container)" fileKey="`[sites.\"<site>\".database]`, one table per site name" />

Which database one site runs on. Written for every site, and it names two independent things: `type` is the engine, `host` is whose server. A table with no `host` means fmx's own container for that engine, so being on fmx's MariaDB is stated rather than implied by a missing table.

| Key | Default | Meaning |
|---|---|---|
| `type` | `mariadb` | database engine: `mariadb` or `postgres`. This is Frappe's own `db_type`. MySQL is not a supported backend |
| `host` | (none) | database server hostname or IP. Absent means fmx's own container for this engine |
| `port` | engine default | database server port; absent takes `3306` for MariaDB and `5432` for Postgres |
| `name` | required when external | schema (database) name for this site |
| `user` | (none) | login user for the schema; absent means equal to `name`, and it must equal `name` on a v15 bench |
| `ca` | (none) | host path to the CA bundle; required when the server enforces TLS |
| `check_hostname` | `true` | verify the server certificate names the host dialled. Set `false` only for a certificate that cannot name it |

```toml
# fmx's own MariaDB, which is what a site gets by default
[sites."mybench.localhost".database]
type = "mariadb"

# a server fmx does not own
[sites."shop.localhost".database]
type = "mariadb"
host = "db.example.com"
port = 3306
name = "app_prod"
user = "app_prod"
ca = "/etc/ssl/certs/db-ca.pem"
```

<Callout type="info" title="Postgres">
`type = "postgres"` works on fmx's own server (no `host`) and on one you run (`host` set).

fmx's Postgres container runs only while some site uses it, and its major version is pinned: Postgres has no automatic datadir upgrade, so fmx will never move you across a major by changing an image tag.

Frappe's framework supports Postgres and ERPNext's support is newer than fmx's confidence in it, so verify your own apps rather than assuming parity with MariaDB.
</Callout>

Passwords never live here: the site's database password goes into `site_config.json`.

**Set via:** `fmx create BENCH --db-host ... --db-name ...`; `fmx update BENCH --db-ca` reinstalls the CA after a rotation.

**See also:** [Attach an external database](/tasks/attach-an-external-database)

---

### `[redis]` [#redis]

<PropertyMeta defaultValue="(absent)" fileKey="`[redis]`" />

External Redis for the whole bench. Absent means fmx starts and manages the per-bench `redis-cache` and `redis-queue` containers.

| Key | Default | Meaning |
|---|---|---|
| `cache` | required | Redis URL for the framework cache |
| `queue` | required | Redis URL for the queue and realtime |

```toml
[redis]
cache = "redis://r.example:6379/0"
queue = "redis://r.example:6379/1"
```

The two sides are independent, and a **split is a first-class shape**: each key names a redis fmx does not own, and an absent key leaves that side on fmx's own per-bench container. Moving only the queue out is the usual managed-redis setup, because the queue is the stateful half where a provider's durability and failover earn their keep, while the cache is throwaway and latency-sensitive.

```toml
[redis]
queue = "redis://r.example:6379/1"   # cache absent: stays on fmx's redis-cache container
```

An absent `[redis]` table means both sides are fmx's. A table naming neither side is refused, since that is what dropping the table already says.

<Callout type="error" title="Cache and queue need different logical databases">
Loading the config fails when they share one. A restore calls `frappe.cache.delete_keys("")`, a mass delete, so a shared index would wipe the queue along with the cache.
</Callout>

**Set via:** `fmx create BENCH --redis-cache URL --redis-queue URL` at create time; `fmx update BENCH --redis-cache URL` and/or `--redis-queue URL` afterwards, with `--no-redis-cache`, `--no-redis-queue` and `--no-redis` to bring a side (or both) back to fmx's own per-bench redis containers.

Either side can be moved on its own, and `--no-redis-cache`/`--no-redis-queue` bring one side back while leaving the other alone; `--no-redis` brings both back. Realtime rides the queue endpoint: `redis_socketio` is set from `redis_queue`, and frappe v16's realtime reads `redis_queue` directly, so moving the queue out moves realtime with it.

**Queued jobs are the one thing that cannot be regenerated, so the queue side is gated.** Before moving the queue, fmx counts what is still pending on the server being left; if anything is, it pauses the producers (Frappe's `maintenance_mode`, which also makes the scheduler inactive, plus the nginx 503) and waits for the workers to clear the backlog, so there is nothing to migrate.

That wait is deliberately unbounded, since its scale is the queue rather than a job: it reports the remaining count each poll, and Ctrl-C aborts it, resuming producers and changing nothing.

`--abandon-queued` is the way to skip the wait: it switches anyway and those jobs are never run. An empty queue needs no window and switches straight through.

The cache and realtime are deliberately NOT gated: the cache holds derived data (doctype meta, table columns) that is regenerated on the first miss and *wants* to be cold after a cutover, and realtime is pub/sub with nothing at rest.

fmx never copies redis data in either direction, because a copy would carry the old server's worker-registry keys (workers that no longer exist, jobs recorded as started by them), and the transports that could do it (`SYNC`, `MIGRATE`, `DEBUG`) are exactly what managed providers block.

Recent job history in `rq:failed`/`rq:finished` (what the RQ Job doctype reads) does not survive a queue cutover either.

Changing the endpoints re-renders the compose file and recreates the whole bench, because the two per-bench redis containers appear or disappear with this table and every process holds its connection from start-up.

Queued jobs and cached sessions do **not** move with the endpoint: anything still in the old queue is left there, and sessions are invalidated by the cache change. Workers drain first, so in-flight jobs finish before the switch (see [`[workers]`](#workers)).

---

### `[[apps]]` [#apps]

<PropertyMeta fileKey="`[[apps]]` (the legacy name `[[apps_list]]` is still read)" />

Apps to install. Read by `fmx create --config` and `fmx bake --config`, and built from `fmx create --apps`. fmx never writes this array back, so a bench's own `bench_config.toml` normally has none; the installed apps are whatever the workspace or the image carries, and `fmx info` lists them.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | app module name, e.g. `erpnext` |
| `repo` | required | `owner/repo`, or a full HTTPS or `git@` URL |
| `ref` | (none) | branch, tag, or 40-character commit SHA |
| `repo_url` | (derived) | full clone URL; derived from `repo` when absent |
| `shallow_clone` | `true` | clone with `--depth 1` |
| `subdir_path` | (none) | path inside a monorepo holding the app |
| `symlink` | `false` | symlink the monorepo subdirectory instead of copying it |
| `hooks` | (none) | per-app build hooks `before_deps`, `after_deps`, `before_build`, `after_build`, plus a nested `host` table with the same four |

```toml
[[apps]]
name = "erpnext"
repo = "frappe/erpnext"
ref = "version-15"
```

Frappe is installed first whether or not it appears here.
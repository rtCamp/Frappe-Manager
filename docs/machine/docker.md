# Docker networks, volumes and compose files

The Docker objects fmx creates, who may reach whom, and where the state lives.


| Network | Scope | Carries |
|---------|-------|---------|
| `fm-frontend-network` | shared, external to the bench compose | `nginx`, `frappe`, `socketio`, `schedule` and the workers of **every** bench, plus `nginx-proxy`. The only route into a bench. |
| `fm-backend-network` | shared, external to the bench compose | `frappe`, `schedule`, the workers and `adminer` of every bench, plus `mariadb` and `postgres`. |
| `fm__<bench>__site-network` | one per bench | Every container of that bench, including Redis and mailpit, which are on nothing else. |

!!! warning "The shared networks are shared, not isolated"
    Both global networks span every bench on the host, so containers from different benches can reach each other on them. Only the per-bench `site-network` is private, which is why bench nginx upstreams resolve the network-scoped aliases `frappe-site` and `socketio-site`.

    The bare name `frappe` also resolves on the shared frontend network, where Docker DNS would round-robin across every bench's frappe container.

---

## Docker volumes {#volumes}

- `fm-mariadb-data`: MariaDB data on macOS. Linux bind-mounts `services/mariadb/data/` instead.
- `fm__<bench>__fm-sockets`: the supervisorctl unix socket, shared by every process container in the bench. This is what lets [`fmx`](../reference/bench-container.md) drive supervisor from any of them.
- `fm__<bench>__redis-cache-data`, `fm__<bench>__redis-queue-data`: Redis persistence.
- `fm__<bench>__mailpit-data`: the mailpit message database.

How the workspace reaches the containers is the other thing the runtime decides. A `mount` bench binds the whole directory as `./workspace:/workspace` into `frappe`, `nginx`, `socketio`, `schedule` and every worker: one filesystem, so a code change is visible to all of them at once, and in `dev` `bench watch` rebuilds assets without a restart.

An `image` bench carries the code and built assets in its image instead, binding in only the whole `sites/` directory, `logs` and `config`, so nothing on the host can mask what was baked; `sites/assets` there is a symlink into the image's own asset directory, kept so the bench looks the same with or without the bind.

Either way it is a bind mount, not a Docker volume.

---

## Compose file structure {#compose-files}

A bench is three compose files layered together: `docker-compose.yml` always, `docker-compose.workers.yml` whenever the bench has workers, and `docker-compose.admin-tools.yml` when admin tools are enabled. The workers and admin-tools files declare the site network and the `fm-sockets` volume as `external`, so the core file owns them.

`fmx` wires all of the present files up for you, and exposes that wiring:

```bash
fmx compose mybench ps
fmx compose mybench logs -f frappe
```

---

## Image tags {#image-tags}

fmx's stack images are tagged with the fmx version that pulled them: `ghcr.io/rtcamp/frappe-manager-<service>:v<fmx-version>`, for example `ghcr.io/rtcamp/frappe-manager-frappe:v0.19.0` and `ghcr.io/rtcamp/frappe-manager-nginx:v0.19.0`. A `.dev` version yields a `.dev` tag.

An `image`-runtime bench replaces both fmx stack images with its own bake. `fmx bake` builds a pair: the app image, used for `frappe`, socketio, schedule and the workers, and a companion `<repo>-nginx:<tag>` from the `app-assets` stage, carrying the built frontend bundles for `nginx`.

The app tag is always named on the command line (`--app-image`); the companion defaults to the same tag with `-nginx` on the repository, or `--nginx-image` names it explicitly. Either way the pairing is recorded, not derived again later: bake stamps an `fm.nginx.image` label on the app image naming its companion, and the two are deployed and pruned together.

The repository comes from [`image`](../reference/configuration/deploy.md#images) in `bench_config.toml` and the tag from [`[deployments]`](../reference/configuration/state.md#deployments). `fmx info <bench>` shows the pinned tag and the deploy history.

`fmx self update-images` pulls the current set.

---

**See also:** [The request path](request-path.md), [Workspace layout](workspace.md)

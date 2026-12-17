# Docker networks, volumes and compose files (/lookup/docker)

## Networks [#networks]

| Network | Scope | Carries |
|---|---|---|
| `fm-frontend-network` | shared, external to the bench compose | `nginx`, `frappe`, `socketio`, `schedule` and the workers of **every** bench, plus `nginx-proxy`. The only route into a bench |
| `fm-backend-network` | shared, external to the bench compose | `frappe`, `schedule`, the workers and `adminer` of every bench, plus `mariadb` and `postgres` |
| `fm__<bench>__site-network` | one per bench | every container of that bench, including Redis and mailpit, which are on nothing else |

<Callout type="warn" title="The shared networks are shared, not isolated">
Both global networks span every bench on the host: containers from different benches can reach each other on them. Only the per-bench `site-network` is private, which is why bench nginx upstreams resolve the network-scoped aliases `frappe-site` and `socketio-site` rather than the bare name: `frappe` alone resolves on the shared frontend network, where Docker DNS round-robins across every bench's frappe container.
</Callout>

## Volumes [#volumes]

| Volume | Holds |
|---|---|
| `fm-mariadb-data` | MariaDB data, macOS only (Linux bind-mounts `services/mariadb/data/` instead) |
| `fm__<bench>__fm-sockets` | the supervisorctl unix socket, shared by every process container in the bench; what lets [the in-container `fmx`](/lookup/bench-container) drive supervisor from any of them |
| `fm__<bench>__redis-cache-data`, `fm__<bench>__redis-queue-data` | Redis persistence |
| `fm__<bench>__mailpit-data` | the mailpit message database |

| Runtime | Workspace bind mount | `sites/assets` |
|---|---|---|
| `mount` | whole directory, `./workspace:/workspace`, into `frappe`, `nginx`, `socketio`, `schedule` and every worker: one filesystem, so `bench watch` rebuilds assets with no restart | a real built directory |
| `image` | code and built assets ship in the image; only `sites/`, `logs` and `config` are bound in, so nothing on the host can mask what was baked | a symlink to `/workspace/frappe-bench/assets`, where the app image keeps the real files, resolved inside each container |

Either way it is a bind mount, never a Docker volume.

## Compose file structure [#compose-files]

A bench is three compose files layered together: `docker-compose.yml` always, `docker-compose.workers.yml` whenever the bench has workers, `docker-compose.admin-tools.yml` when admin tools are enabled. The workers and admin-tools files declare the site network and `fm-sockets` volume `external`, so the core file owns them.

```bash
fmx compose mybench ps
fmx compose mybench logs -f frappe
```

## Image tags [#image-tags]

| Fact | Detail |
|---|---|
| fmx stack image tag | `ghcr.io/rtcamp/frappe-manager-<service>:v<fmx-version>` (a `.dev` fmx version yields a `.dev` tag) |
| `image` runtime | replaces both stack images with its own bake: the app image (`frappe`, `socketio`, `schedule`, workers) and a companion `<repo>-nginx:<tag>` built from the `app-assets` stage, for `nginx` |
| Companion naming | `--nginx-image` if given, else same tag with `-nginx` on the repository |
| Pairing record | `fmx bake` stamps an `fm.nginx.image` label on the app image naming its companion; the pair is deployed and pruned together, never re-derived |
| Repository / tag source | repository from [`image`](/lookup/configuration/deploy#images) in `bench_config.toml`; tag from [`[deployments]`](/lookup/configuration/state#deployments) |
| Pulling the current set | `fmx self update-images` |
| Learning a newer build exists | `fmx self update-images --check` for the stock set, `fmx info BENCH --check-registry` for a bench's own image. Both read a manifest and pull nothing. What they learn is cached under `~/.cache/fm`, and `fmx info` reports from that cache with its age, so the card costs nothing on an offline host. A reference no registry can answer, a local-only `local/shop:v1`, says the registry did not answer |
| Air-gapped or preloaded host | a first install, the 1.0 migration's image pulls, and `fmx services start` only pull what's missing, by local index, never by asking the registry; if every stock image is already there (`docker load`, a side-load), nothing ever dials out. A digest-pinned stock image's local copy is judged by the SAME digest, not by the tag merely existing: a genuine `docker load` drops `RepoDigests` entirely, and that emptiness is what lets the paired tag it also carries count as present. A paired tag that DOES carry `RepoDigests`, disagreeing with the pin, is a stale pull from before a version bump, not a load, and is pulled like any other missing image, closing the gap where an older same-tag image used to read as present and skip the pull. A service that is genuinely missing and cannot be pulled fails `fmx services start` with `Could not start fmx's <service>: <cause>` |

**See also:** [The request path](/understand/request-path), [Workspace layout](/lookup/workspace)
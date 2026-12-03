# Workspace layout

Every file fmx owns on disk, and which of them are yours to edit.


fmx keeps everything under a single root directory (default `~/frappe/`).

!!! info "Relocate with an environment variable"
    Set `FRAPPE_MANAGER_HOME` before any fmx command to use a custom location:
    ```bash
    export FRAPPE_MANAGER_HOME=/srv/frappe
    ```

<div class="annotate" markdown>

```tree title="~/frappe/ (Frappe Manager root)"
~/frappe/
│
├── 📄 fm_config.toml                    # (1)
│
├── 📁 logs/
│   └── fm.log                           # (2)
│
├── 📁 backups/
│   └── migrations/
│       └── 12-Apr-26--14-30-45/         # (3)
│
├── 📁 archived/                         # (4)
│
├── 📁 locks/                            # (5)
│
├── 📁 cache/                            # (6)
│   └── bake/
│
├── 📁 services/                         # (7)
│   ├── docker-compose.yml
│   ├── secrets/                         # (8)
│   ├── mariadb/
│   │   ├── conf/
│   │   └── data/                        # (9)
│   ├── postgres/
│   │   └── data/                        # (10)
│   └── nginx-proxy/
│       ├── ssl/
│       │   ├── acmesh/
│       │   │   ├── .acme.sh/            # (11)
│       │   │   └── example.com/
│       │   │       ├── fullchain.pem
│       │   │       └── key.pem
│       │   └── custom/
│       │       └── byo.example.com/     # key.pem, fullchain.pem, ca.pem
│       ├── certs/                       # (12)
│       │   ├── example.com.crt → /usr/share/nginx/ssl/acmesh/example.com/fullchain.pem
│       │   └── example.com.key → /usr/share/nginx/ssl/acmesh/example.com/key.pem
│       ├── vhostd/                      # (13)
│       │   └── example.com
│       └── confd/                       # (14)
│
└── 📁 sites/                            # (15)
    ├── mybench.localhost/
    │   ├── 📄 bench_config.toml         # (16)
    │   ├── docker-compose.yml           # (17)
    │   ├── docker-compose.workers.yml
    │   ├── docker-compose.admin-tools.yml
    │   ├── backups/
    │   │   └── migrations/              # (18)
    │   ├── configs/                     # (19)
    │   │   ├── adminer/
    │   │   └── nginx/
    │   │       ├── conf/
    │   │       │   ├── conf.d/default.conf     # (20)
    │   │       │   ├── custom/real-ip.conf     # (21)
    │   │       │   └── http_auth/              # (22)
    │   │       └── logs/                # (23)
    │   └── workspace/
    │       └── frappe-bench/            # (24)
    │           ├── apps/                # (25)
    │           │   ├── frappe/
    │           │   ├── erpnext/
    │           │   └── custom_app/
    │           ├── sites/               # (26)
    │           │   ├── apps.txt
    │           │   ├── assets → /workspace/frappe-bench/assets
    │           │   ├── common_site_config.json
    │           │   ├── currentsite.txt
    │           │   └── mybench.localhost/
    │           │       └── site_config.json
    │           ├── logs/                # (27)
    │           │   ├── web.log
    │           │   ├── web.error.log
    │           │   ├── web.dev.log
    │           │   ├── worker.log
    │           │   └── schedule.log
    │           ├── config/              # (28)
    │           └── env/                 # (29)
    │
    └── prod.example.com/
        └── ... (same structure)
```

</div>

1. **Global configuration**: machine-wide fmx settings (ngrok token, DNS credentials, log level, frontend network addressing).
2. **CLI operation log**: everything every `fmx` command did; see [Logs and debugging](../logs.md#fm-log-rotation) for its rotation and level.
3. **Migration backups**: one directory per migration session, named `%d-%b-%y--%H-%M-%S`, with a per-bench subdirectory inside.
4. **Archived benches**: benches moved aside by `fmx migrate --on-failure=archive`.
5. **Host and bench locks**: the flock files behind [Process locks](../locks.md), `migration.lock` and one `bench-<name>.lock` per bench.
6. **Bake's build context**: where `fmx bake` stages the multi-GB provisioned tree, unless [`TMPDIR`](../configuration/environment.md#env-other) is set, since `/tmp` is often a small RAM-backed tmpfs.
7. **Global services**: the `mariadb`, `postgres` and `nginx-proxy` stack.
8. **Database secrets**: `db_password.txt` and `db_root_password.txt` for MariaDB, `postgres_root_password.txt` for Postgres, mounted into their containers as Docker secrets.
9. **MariaDB data**: Linux only. macOS uses the named volume `fm-mariadb-data` to avoid bind-mount slowness.
10. **Postgres data**: bind-mounted on every platform; see [`postgres`](services.md#postgres) below.
11. **acme.sh installation**: the certificate automation tool and its state.
12. **Certificate symlinks**: what `nginx-proxy` actually reads. Each link's target is a container path (the proxy mounts `ssl/` at `/usr/share/nginx/ssl`), pointing at the real files in `ssl/acmesh/<domain>/`, `ssl/dev/<domain>/` or `ssl/custom/<domain>/`.
13. **Per-domain vhost snippets**: the HTTP-to-HTTPS redirects written by `fmx ssl add`.
14. **Global nginx `conf.d`**: fmx's own snippets (the `fmx services trusted-proxies` config, `fm_headers.conf`, and `fm-forwarded-trust.conf`, always present, defining `$fm_client_scheme` and `$fm_https_suffix`, regenerated by fmx) plus custom server blocks for non-fmx Docker projects.
15. **All benches**: one subdirectory per bench.
16. **Bench configuration**: environment, runtime, SSL, upload limit, restart policy, auth, worker care.
17. **Compose files**: the layered core, workers and admin-tools stacks.
18. **Bench migration backups**: `bench_config.toml`, compose files and a gzipped DB dump per migration session.
19. **fmx-managed container config**: bind-mounted into the bench's nginx and adminer containers.
20. **Bench nginx server block**: rendered from the site map; do not hand-edit, `fmx` regenerates it.
21. **Real client IP restoration**: generated by fmx, refreshed on every `fmx start`.
22. **Basic auth**: the htpasswd file backing `fmx auth`.
23. **Bench nginx logs**: the structured JSON access log and the error log.
24. **Frappe workspace**: the standard bench directory layout.
25. **Installed apps**: frappe, erpnext and your own. Live-mounted in `mount` runtime, baked into the image in `image` runtime.
26. **Site files and assets**: frappe site configuration and data; `assets` is a real built directory in `mount` runtime, a symlink to the image's own `/workspace/frappe-bench/assets` in `image` runtime.
27. **Application logs**: web, worker and scheduler output. See [Logs and debugging](../logs.md).
28. **Process config**: the split `*.fm.supervisor.conf` files fmx generates, plus the `fm-web-server.sh` gunicorn wrapper.
29. **Python virtualenv**: this bench's packages.

!!! info "One cache file lives outside this tree"
    `~/.cache/fm/recent_sites.json` tracks recently used benches for shell completion and prompts. It ignores `FRAPPE_MANAGER_HOME`: it is always under the real home directory, never under a relocated fmx root.

!!! warning "Do not edit workspace files directly"
    Files under `workspace/frappe-bench/` belong to frappe and bench. Use `fmx shell` and `bench` commands instead.

---

**See also:** [Configuration files](../configuration/index.md), [When fmx writes to your files](../state-changes.md)

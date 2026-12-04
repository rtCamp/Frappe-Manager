# Directory layout

## Where the files live {#directory-layout}

Only the paths that hold configuration or credentials. The [Architecture reference](../architecture/index.md) has the annotated tree of everything else.

```
~/frappe/                                    ← FRAPPE_MANAGER_HOME
├── fm_config.toml                           ← Global config
├── logs/fm.log                              ← CLI log (auto-rotates, see below)
├── services/
│   ├── docker-compose.yml                   ← Global services compose
│   ├── nginx-proxy/ssl/acmesh/              ← acme.sh certificate store
│   ├── nginx-proxy/ssl/custom/              ← imported custom certificates (fmx ssl add --custom)
│   ├── mariadb/conf/                        ← mariadb configuration
│   └── secrets/                             ← mariadb root and user password files
└── sites/<benchname>/
    ├── bench_config.toml                    ← Bench config
    ├── docker-compose.yml                   ← Main compose
    ├── docker-compose.workers.yml           ← Workers compose
    ├── docker-compose.admin-tools.yml       ← Admin tools compose
    ├── configs/nginx/conf/                  ← Bench nginx config, including the custom/ overlay
    └── workspace/frappe-bench/sites/        ← common_site_config.json and per-site site_config.json
```

Rotation size and backup count for `fm.log` are in [`fm.log` rotation](../logs.md#fm-log-rotation).

Inside `configs/nginx/conf/`, fmx owns three files and rewrites them on every `fmx start`: `custom/real-ip.conf` from the frontend network subnet, plus the basic-auth server and map confs it derives from [`[auth]`](security.md#auth). Editing those is pointless.

Other files you drop into `custom/` are left alone, `custom/upload-limit.conf` among them, which is why `upload_limit` changes go through `fmx update` rather than the file.

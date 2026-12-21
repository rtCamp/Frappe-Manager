# Certificate files and credential security (/lookup/ssl-certificate-files)

## File locations [#certificate-file-locations]

Everything lives under the global nginx-proxy service directory.

| Path | Purpose |
|---|---|
| `~/frappe/services/nginx-proxy/ssl/acmesh/.acme.sh/` | acme.sh installation and its own certificate database |
| `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/fullchain.pem` | certificate chain fmx installs |
| `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/key.pem` | private key |
| `~/frappe/services/nginx-proxy/ssl/dev/ca/` | local dev CA (`rootCA.pem`, `rootCA-key.pem`, `.installed` sentinel) |
| `~/frappe/services/nginx-proxy/ssl/dev/<domain>/` | dev leaf certificate and key |
| `~/frappe/services/nginx-proxy/ssl/custom/<domain>/` | imported custom certificate: `key.pem`, `fullchain.pem`, and `ca.pem` when `--ca` was given |
| `~/frappe/services/nginx-proxy/certs/<domain>.crt` | symlink nginx-proxy reads for the chain |
| `~/frappe/services/nginx-proxy/certs/<domain>.key` | symlink nginx-proxy reads for the key |
| `~/frappe/services/nginx-proxy/vhostd/<domain>` | HTTP to HTTPS redirect snippet |
| `~/frappe/services/nginx-proxy/confd/<domain>.conf` | server block for a standalone domain |
| `~/frappe/services/nginx-proxy/external_domains.toml` | registry of standalone domains |

## Credential security [#security-notes]

| Fact | Detail |
|---|---|
| Where DNS credentials sit | plain text under `[ssl.dns_providers]`: globally in `~/frappe/fm_config.toml`, per bench in that bench's `bench_config.toml` |
| Restrict access | `chmod 600 ~/frappe/fm_config.toml` |
| Removing a credential | see the `--remove` table on [Issue a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed#saving-more-than-one-credential-set) for exactly what gets deleted, and when fmx refuses to guess |
| Token scope | a per-zone Cloudflare API Token can be revoked in isolation; the Global API Key cannot |

**See also:** [Issue an HTTPS certificate](/tasks/issue-https-certificate), [Keep certificates renewed](/tasks/keep-certificates-renewed), [Configuration: DNS providers](/lookup/configuration/security#dns-providers)
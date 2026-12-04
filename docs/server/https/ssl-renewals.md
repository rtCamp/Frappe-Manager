# Renewals and troubleshooting

This page covers what happens after a certificate is issued: the renewal cron, what to check when something fails, where the files live on disk, and the credential security notes. See [HTTPS certificates](ssl.md) for issuing a certificate in the first place.

## Renewals {#renewals}

Let's Encrypt certificates are valid for 90 days. fmx treats a certificate as due when fewer than 30 days remain; one that is not due is reported and left alone unless you pass `--force`.

A custom certificate is never renewed: `fmx ssl renew` answers with a reminder to re-import and changes nothing, whatever its age (see [Bringing your own certificate](ssl-custom.md#custom-certificates)).

```bash
fmx ssl renew mybench                        # every certificate on one bench
fmx ssl renew all                            # every bench
```

Renewal resolves a DNS-01 certificate's credentials afresh every time, from the `dns_provider` label recorded on the certificate, so rotating a Cloudflare token means re-saving it under the same label and nothing else.

If acme.sh has no record of a certificate (its account was reset, or its files were removed by hand), renewal falls back to a full re-issue instead of failing, printing `Certificate not found in acme.sh, re-issuing`. That is a fresh ACME challenge, so it counts against the same weekly duplicate-certificate rate limit as any other issuance.

`--test-ca` rehearses a renewal against Let's Encrypt's staging CA the same way it does for `fmx ssl add` ([details](ssl.md#before-you-start)): nothing is kept, so check a suspected problem there before spending a real attempt. `FM_LETSENCRYPT_STAGING` ([details](../../reference/configuration/environment.md#env-fm-letsencrypt-staging)) does the same for every issue and renew, without passing the flag each time.

Because fmx ships no scheduler, add the cron job yourself. acme.sh itself is installed with its own cron disabled (`--nocron`): left on, it would renew certificates outside fmx's bookkeeping, so nginx keeps serving a stale copy forever after. This cron job is the only renewal path, not a backstop for one acme.sh would otherwise run on its own.

```bash
crontab -e
```

```
0 3 * * * fmx ssl renew all
```

Running it daily is safe: certificates that are not due are skipped. Certificate lifetimes are also shrinking under the CA/Browser Forum schedule adopted in 2025 (200 days from March 2026, 100 from March 2027, 47 from March 2029), so manual renewal will stop being practical.

`fmx ssl renew all` continues past a bench that fails, then exits nonzero naming every bench that failed: a cron alert should watch that exit code, not just the output. A certificate that renewed but could not be linked into nginx also counts as a failure there, because the old certificate is what visitors keep seeing until that is fixed by hand.

!!! tip "Check the cron environment"
    Cron runs with a minimal `PATH`. Use the absolute path to `fmx` in the crontab entry, or set `PATH` at the top of the crontab, otherwise the job fails silently every night.

## Troubleshooting

Start here:

```bash
# Does the domain resolve to this server?
dig +short example.com

# Is port 80 reachable from outside? (HTTP-01)
curl -v http://example.com/.well-known/acme-challenge/test

# What certificate is actually being served, and does it verify?
openssl s_client -connect example.com:443 -servername example.com < /dev/null 2>&1 \
  | grep -E "^(depth|verify|subject|issuer)"

# Are the containers up?
fmx list
```

### HTTP-01 failures

| Symptom | Cause | Fix |
|---|---|---|
| `Domain 'example.com' is not configured for bench 'mybench'` | The domain is neither the bench name nor an alias | `fmx domain add mybench example.com`, then retry |
| Connection refused on port 80 | Firewall or security group | Open port 80 to the internet |
| Connect timeout | A record points elsewhere | Correct the A record and wait for the TTL to expire |
| Let's Encrypt gets an unexpected response from `/.well-known/acme-challenge/` | Another web server is answering port 80 | Stop or move it; only fmx's nginx-proxy should own port 80 |
| Rate limit refusal | More than 5 certificates for the same name set this week | Wait, and use `--test-ca` while experimenting |

### DNS-01 failures

| Symptom | Cause | Fix |
|---|---|---|
| acme.sh reports the TXT record is missing | The Cloudflare API call did not take effect, or a stale record from a failed run is still in the zone | Delete leftover `_acme-challenge.example.com` TXT records in the Cloudflare dashboard, then retry |
| Cloudflare rejects the request | Token lacks **Zone > DNS > Edit**, or was scoped to a different zone | Recreate the token from the **Edit zone DNS** template and re-save it |
| `Failed to get DNS credentials` | No credentials stored for this bench or globally | `fmx ssl dns-config cloudflare --show` to confirm, then re-save |
| Delegation validation fails with `--cname` | The `_acme-challenge` CNAME is missing or points at the wrong target | Expected target is `_acme-challenge.<value of --cname>`; fix the record, or poll with `--wait-for-dns` in standalone mode |
| `DNS provider 'acct-b' is not configured` | The certificate's `dns_provider` label is stored at neither bench nor global scope | `fmx ssl dns-config cloudflare --show` lists every label it can see; store the missing one with `--name acct-b`, or re-issue the certificate against a label that exists |

### Certificate errors in the browser

| Symptom | Cause | Fix |
|---|---|---|
| `NET::ERR_CERT_DATE_INVALID` | Expired, because nothing renewed it | `fmx ssl renew mybench`, then fix the cron job |
| `NET::ERR_CERT_COMMON_NAME_INVALID` | The name you visited is not in the certificate | `fmx ssl list mybench` to see which domains are covered; a wildcard does not cover the apex |
| A `--dev` certificate is untrusted in Firefox or Chrome, but fine in `curl` | The CA reached the system store but `certutil` was missing, so the NSS databases were skipped | Install `libnss3-tools` (Debian/Ubuntu) or `nss-tools` (Fedora), delete `~/frappe/services/nginx-proxy/ssl/dev/ca/.installed`, then re-run `fmx ssl add ... --dev` |
| Clock skew warning | Host clock is wrong | `sudo timedatectl set-ntp true` |
| `ERR_TOO_MANY_REDIRECTS` behind Cloudflare | The domain is proxied (orange-clouded) but the host has no trusted proxies configured, so fmx's redirect keys on a connection scheme that is always http | `fmx services trusted-proxies set --cdn cloudflare` ([details](ssl-topology.md#behind-proxy)) |

### Renewal failures

| Symptom | Fix |
|---|---|
| Cron ran but nothing renewed | Confirm `fmx` resolves in the cron environment; run the same command by hand to see the real error |
| A renewal fails where issuance worked | Inspect acme.sh's own view of the certificate: `fmx ssl acme-sh --info -d example.com` |
| Cloudflare credentials were rotated | Re-save with `fmx ssl dns-config cloudflare --api-token NEW_TOKEN`, then `fmx ssl renew mybench --force` |
| `fmx ssl list --standalone` shows `no_vhost` | The domain's nginx vhost went missing (container recreated, or the file was edited or deleted by hand); `fmx ssl renew --standalone DOMAIN` restores it automatically before renewing, and `fmx ssl renew --standalone all` does the same for every missing one in one pass |

`fmx ssl acme-sh` is an escape hatch straight into the bundled acme.sh, for inspection and recovery: fmx does not see what you change through it, and a bare `--renew ... --force` run there desyncs fmx's own bookkeeping. See [`fmx ssl acme-sh`](../../commands/ssl.md#fmx-ssl-acme-sh).

## Orphaned certificates

`fmx domain remove` drops a domain from the bench but leaves its certificate and private key on disk: nothing deletes them on its own. `fmx ssl list` flags that domain `orphaned`, and `fmx ssl remove BENCH/DOMAIN` still works on it to clear the files.

Re-adding the same domain with `fmx domain add` puts that certificate straight back into service with no issuance step, whatever its age: one that expired while orphaned comes back expired. Check `fmx ssl list` after re-adding an alias that once had a certificate, and renew or remove it if the date is stale.

## Certificate file locations

Everything lives under the global nginx-proxy service directory:

| Path | Purpose |
|------|---------|
| `~/frappe/services/nginx-proxy/ssl/acmesh/.acme.sh/` | acme.sh installation and its own certificate database |
| `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/fullchain.pem` | Certificate chain fmx installs |
| `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/key.pem` | Private key |
| `~/frappe/services/nginx-proxy/ssl/dev/ca/` | Local dev CA (`rootCA.pem`, `rootCA-key.pem`, `.installed` sentinel) |
| `~/frappe/services/nginx-proxy/ssl/dev/<domain>/` | Dev leaf certificate and key |
| `~/frappe/services/nginx-proxy/ssl/custom/<domain>/` | Imported custom certificate: `key.pem`, `fullchain.pem`, and `ca.pem` when `--ca` was given |
| `~/frappe/services/nginx-proxy/certs/<domain>.crt` | Symlink nginx-proxy reads for the chain |
| `~/frappe/services/nginx-proxy/certs/<domain>.key` | Symlink nginx-proxy reads for the key |
| `~/frappe/services/nginx-proxy/vhostd/<domain>` | HTTP to HTTPS redirect snippet |
| `~/frappe/services/nginx-proxy/confd/<domain>.conf` | Server block for a standalone domain |
| `~/frappe/services/nginx-proxy/external_domains.toml` | Registry of standalone domains |

## Security notes

- **Credentials.** Cloudflare credentials sit in plain text under `[ssl.dns_providers]`: globally in `~/frappe/fm_config.toml`, per bench in that bench's `bench_config.toml`. Restrict permissions with `chmod 600 ~/frappe/fm_config.toml`.
- **Removing credentials.** See the `--remove` table on [DNS-01 and wildcard certificates](ssl-dns.md#2-save-credentials) for exactly what gets deleted and when fmx refuses to guess.
- **Token scope.** A per-zone API Token can be revoked in isolation; the Global API Key cannot.

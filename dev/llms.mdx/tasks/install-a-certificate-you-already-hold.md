# Installing a certificate you already hold (/tasks/install-a-certificate-you-already-hold)

Import a certificate you already hold instead of issuing one:

```bash
fmx ssl add mybench/example.com --custom --cert ./example.com.crt \
  --key ./example.com.key
```

Check it the same way as any certificate:

```bash
fmx ssl list mybench
curl -I https://example.com
```

`--custom` means no ACME account, no challenge, no call to Let's Encrypt: fmx validates the files, copies their bytes into `~/frappe/services/nginx-proxy/ssl/custom/<domain>/`, symlinks them into the proxy, writes the HTTP to HTTPS redirect, and records `ssl_type = "custom"` in the bench's `bench_config.toml`, the same as [any other certificate](/tasks/issue-https-certificate#what-fmx-ssl-add-does).

## Before you start [#before-you-start]

- The domain is already configured on the bench: `fmx domain add mybench example.com` first if it is an alias.
- `--cert` is the full chain (leaf first, then intermediates), PEM, and fmx copies the bytes verbatim: nginx serves exactly what you supply.
- `--key` is the matching private key, also PEM and unencrypted. Decrypt a password-protected key first.

<Callout type="warn" title="fmx will not rotate this certificate">
Renewal stays your job. `fmx ssl renew` reports a custom certificate and changes nothing, at any age: fmx keeps only the imported bytes, not the paths to your original files, and it never re-issues a certificate it did not create.

When you have a replacement, run `fmx ssl add BENCH/DOMAIN --custom` again with the new files. Expiry shows up in `fmx ssl list` like any other certificate, so put the date in whatever calendar your issuer's renewals already live in.
</Callout>

## Replacing one in place [#replacing-one-in-place]

```bash
fmx ssl add mybench/example.com --custom --cert ./new.crt --key ./new.key --yes
```

Re-running `fmx ssl add BENCH/DOMAIN --custom` with new files validates them in full, the same checks as a first import, before the old certificate is touched: a mismatched key, a certificate that does not cover the domain, or one that has already expired refuses with exit 1 and leaves the old certificate serving. Only once the new files pass does the old one get removed, so a bad `--cert`/`--key` pair never leaves the domain on plain HTTP in between.

Replacing one prompts for confirmation, showing the current certificate's expiry, unless `--yes` (or `-y`) is given. A scripted rotation needs the flag, or the command waits on a prompt nothing will answer.

Changing certificate type on a domain, or re-adding the same type without a working replacement in hand, needs `fmx ssl remove BENCH/DOMAIN` first: the domain serves plain HTTP for the gap between the two commands.

## Private CAs [#private-cas]

If the certificate chains to a private CA rather than a public root, pass the CA bundle:

```bash
fmx ssl add mybench/example.com --custom --cert ./example.com.crt \
  --key ./example.com.key --ca ./private-ca.pem
fmx restart mybench --recreate
```

fmx stores it beside the certificate as `ca.pem` and mounts it into the bench's frappe, socketio, schedule and worker containers, setting `NODE_EXTRA_CA_CERTS` and `REQUESTS_CA_BUNDLE` so server-side HTTPS calls to the bench's own domain (PDF rendering, OAuth callbacks, `get_url` fetches) trust it. This is the same mechanism `--dev` uses for fmx's local CA; a bench holding both trusts a combined bundle.

The import rewrites the bench's compose files on the spot. On a bench that is running, it tells you: "Run 'fmx restart BENCH --recreate' to apply it (drains the workers first; running jobs are undisturbed until then)." That command replaces the drifted `frappe`, `socketio`, `schedule` and worker containers so the mount actually lands; a batch of imports needs just one `fmx restart --recreate` at the end. On a bench that isn't running yet, it tells you instead: "Run 'fmx start BENCH' once it is started, to pick up the compose change." since starting a stopped bench already picks up every compose change, nothing left to recreate. A publicly-trusted certificate needs no `--ca` at all.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| Import refused, file missing or unreadable | Wrong path, or permissions | Check the path and that `fmx` can read it |
| Import refused, does not parse as PEM | File is DER, or has stray content around the PEM block | Convert with `openssl x509 -inform der` or clean up the file |
| Import refused, key does not match the certificate | Wrong key paired with this cert | Confirm with `openssl x509 -noout -modulus -in cert.pem \| openssl md5` against the matching key command |
| Import refused, certificate does not cover the domain | SAN (checked first) or CN does not list the domain | Get a certificate issued for this exact name |
| Import refused, certificate has already expired | Expired cert supplied | Get a current one from your issuer |
| Import succeeds with a warning | Fewer than 30 days left on the certificate | fmx cannot renew it for you; plan the next import now |
| `--custom` refused alongside another flag | `--custom` cannot combine with `--dev`, `--standalone`, `--test-ca`, `--cname`, `--dns-provider`, or an explicit `--challenge` | Drop the conflicting flag |

`--custom` is bench mode only, like `--dev`, and the domain must already be configured on the bench.

See [Issuing a certificate](/tasks/issue-https-certificate) for the Let's Encrypt default, and [Issuing a local development certificate](/tasks/issue-a-local-development-certificate) for a locally-trusted certificate with no import needed.
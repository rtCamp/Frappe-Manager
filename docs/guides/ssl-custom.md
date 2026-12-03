# Bringing your own certificate

This page is the non-ACME half of [HTTPS certificates](ssl.md): importing a certificate you already hold with `--custom`, trusting a private CA, and issuing locally-trusted certificates for development with `--dev`. Issuing from Let's Encrypt itself is covered on the main page and its [DNS-01 sibling](ssl-dns.md).

## Bring your own certificate (`--custom`) {#custom-certificates}

```bash
fmx ssl add mybench/example.com --custom --cert ./example.com.crt --key ./example.com.key
```

`--custom` imports a certificate you already have instead of issuing one: no ACME account, no challenge, no call to Let's Encrypt.

fmx validates the files, copies their bytes into `~/frappe/services/nginx-proxy/ssl/custom/<domain>/`, symlinks them into the proxy's `certs/` directory, writes the `vhostd/<domain>` HTTP to HTTPS redirect, and records `ssl_type = "custom"` in the bench's `bench_config.toml`.

It also updates the site's `host_name` under the same rule as an issued certificate: `https://<domain>` when the domain is the site's own name, untouched when it is an alias, warning with the command to set it by hand if that write fails.

Give `--cert` the full chain (leaf first, then intermediates) in PEM: fmx copies the bytes verbatim, and nginx serves exactly what you supply. `--key` must be the matching private key, also PEM and unencrypted; decrypt a password-protected key first.

The import is refused when a file is missing or unreadable, when it does not parse as PEM, when the key does not match the certificate's public key, when the certificate does not cover the domain (SAN is checked first, then CN as the pre-SAN fallback), or when the certificate has already expired.

A certificate with fewer than 30 days left imports with a warning, because fmx cannot renew it for you.

`--custom` is bench mode only, like `--dev`, and the domain must already be configured on the bench (see [Before you start](ssl.md#before-you-start)). It cannot be combined with `--dev`, `--standalone`, `--test-ca`, `--cname`, `--dns-provider`, or an explicitly passed `--challenge`, and `--cert`/`--key`/`--ca` are refused without `--custom`.

!!! warning "fmx will not rotate this certificate"
    Renewal stays your job. `fmx ssl renew` reports a custom certificate and changes nothing, at any age: fmx keeps only the imported bytes, not the paths to your original files, and it never re-issues a certificate it did not create.

    When you have a replacement, run `fmx ssl add BENCH/DOMAIN --custom` again with the new files. Expiry shows up in `fmx ssl list` like any other certificate, so put the date in whatever calendar your issuer's renewals already live in.

Re-running `fmx ssl add BENCH/DOMAIN --custom` with new files validates them in full, the same checks as a first import, before the old certificate is touched: a mismatched key, a certificate that does not cover the domain, or one that has already expired refuses with exit 1 and leaves the old certificate serving.

Only once the new files pass does the old one get removed and the new one take its place, so a bad `--cert`/`--key` pair never leaves the domain on plain HTTP in between.

Replacing one this way prompts for confirmation, showing the current certificate's expiry, unless `--yes` (or `-y`) is given. A scripted rotation needs the flag, or the command waits on a prompt nothing will answer.

### Private CAs (`--ca`)

If the certificate chains to a private CA rather than a public root, pass the CA bundle with `--ca`. fmx stores it beside the certificate as `ca.pem` and mounts it into the bench's frappe, socketio, schedule and worker containers.

It sets `NODE_EXTRA_CA_CERTS` and `REQUESTS_CA_BUNDLE` to point at the bundle, so server-side HTTPS calls to the bench's own domain (PDF rendering, OAuth callbacks, `get_url` fetches) trust it. This is the same mechanism `--dev` already uses for fmx's local CA, and a bench holding both trusts a combined bundle.

The import rewrites the bench's compose files on the spot and tells you to run `fmx start BENCH`, which recreates only the services whose definition changed; the trust is live from that point, and a batch of imports needs just one `fmx start` at the end. A publicly-trusted certificate needs no `--ca` at all.

## Local development certificates (`--dev`) {#local-development-certificates-dev}

```bash
fmx ssl add mybench/mybench.local --dev
```

`--dev` skips Let's Encrypt entirely: no internet, public DNS, or open ports. On first use fmx generates a CA under `~/frappe/services/nginx-proxy/ssl/dev/ca/` and installs it into the host trust store (macOS login keychain, the Linux system CA store, plus Firefox and Chrome NSS databases when `certutil` is present) so browsers accept the leaf certificate.

The CA itself is valid for 10 years (3650 days); only the leaf certificates it signs renew on the 397-day cycle below.

Adding `--dev` onto a domain that already holds a certificate of a different type is refused the same way every other mode is: see [What fmx ssl add does](ssl.md#what-fmx-ssl-add-does) for the remove-then-add path.

Leaf certificates are valid for 397 days, so they never fall inside the 30-day renewal window during normal use. To re-issue one from the same CA, force it:

```bash
fmx ssl renew mybench/mybench.local --force
```

`--dev` is bench mode only and cannot be combined with `--standalone`.

To untrust it again, `fmx ssl ca remove` pulls the CA out of every store that has it; `fmx ssl ca status` shows which ones currently do, and `fmx ssl ca install` puts it back.

`fmx ssl ca remove --delete-ca` goes further: it deletes the CA key and certificate from disk as well as untrusting it everywhere. The next `--dev` certificate then generates a brand new CA, which every client that trusted the old one has to trust again from scratch.

Removal rebuilds the Debian and Ubuntu system bundle as part of clearing the CA, so no dangling link to the deleted anchor is left behind in `/etc/ssl/certs`. See [`fmx ssl ca`](../commands/ssl.md#fmx-ssl-ca) for the full command.

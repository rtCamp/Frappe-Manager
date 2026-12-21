# Issuing a local development certificate (/tasks/issue-a-local-development-certificate)

Get a locally-trusted certificate with no internet, DNS, or open port involved:

```bash
fmx ssl add mybench/shop.local --dev
```

Check it:

```bash
fmx ssl list mybench
curl -I https://mybench.local
```

A `200` with no certificate warning means the host trust store picked up fmx's local CA. On first use fmx generates that CA under `~/frappe/services/nginx-proxy/ssl/dev/ca/` and installs it into the host trust store (macOS login keychain, the Linux system CA store, plus Firefox and Chrome NSS databases when `certutil` is present), so browsers accept the leaf certificate without a prompt.

## Before you start [#before-you-start]

- The domain is already configured on the bench: `fmx domain add mybench mybench.local` first if it is an alias.
- `--dev` is bench mode only, and cannot be combined with `--standalone`.
- Adding `--dev` onto a domain that already holds a certificate of a different type is refused the same way every other mode is: remove it first with `fmx ssl remove BENCH/DOMAIN`.

## Renewing or replacing [#renewing-or-replacing]

The CA itself is valid for 10 years (3650 days); leaf certificates are valid for 397 days, so they never fall inside the normal 30-day renewal window. To re-issue one from the same CA anyway, force it:

```bash
fmx ssl renew mybench/shop.local --force
```

## Untrusting the CA [#untrusting-the-ca]

```bash
fmx ssl ca status             # which stores currently trust it
fmx ssl ca remove             # pull it out of every store that has it
fmx ssl ca install            # put it back
```

`fmx ssl ca remove --delete-ca` goes further: it deletes the CA key and certificate from disk as well as untrusting it everywhere. The next `--dev` certificate then generates a brand new CA, which every client that trusted the old one has to trust again from scratch. Removal rebuilds the Debian and Ubuntu system bundle as part of clearing the CA, so no dangling link to the deleted anchor is left behind in `/etc/ssl/certs`.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| Untrusted in Firefox or Chrome, but fine in `curl` | The CA reached the system store but `certutil` was missing, so the NSS databases were skipped | Install `libnss3-tools` (Debian/Ubuntu) or `nss-tools` (Fedora), delete `~/frappe/services/nginx-proxy/ssl/dev/ca/.installed`, then re-run `fmx ssl add ... --dev` |
| Clock skew warning | Host clock is wrong | `sudo timedatectl set-ntp true` |
| Adding `--dev` is refused on a domain that already has a certificate | A certificate of a different type is already installed | `fmx ssl remove BENCH/DOMAIN` first |

See [`fmx ssl ca`](/lookup/commands/ssl#fmx-ssl-ca) for the full command, and [Issuing a certificate](/tasks/issue-https-certificate) for the publicly-trusted default.
# DNS-01 and wildcard certificates

This page is the DNS-01 half of [Issuing a certificate](ssl.md): issuing through Cloudflare, covering a wildcard domain, and delegating the challenge record when your zone lives elsewhere. Start on the main page first if you have not issued a certificate yet; HTTP-01 is the default and needs no DNS setup at all.

## DNS-01 setup (Cloudflare)

### 1. Create a Cloudflare API Token {#dns-01-cloudflare-api-token}

1. Go to <https://dash.cloudflare.com/profile/api-tokens>
2. **Create Token**, then use the **Edit zone DNS** template, which grants exactly **Zone > DNS > Edit**
3. Restrict **Zone Resources** to the zones you issue for, and copy the token before leaving the page

!!! tip "API Token, not Global API Key"
    The Global API Key grants full account access and cannot be scoped. fmx accepts it (`--api-key` together with `--email`) but the token is the safer credential and needs no email.

### 2. Save credentials

```bash
# Global default: used by every bench that stores nothing of its own
fmx ssl dns-config cloudflare --api-token YOUR_TOKEN

# Per-bench default, which wins over the global one
fmx ssl dns-config cloudflare mybench --api-token DIFFERENT_TOKEN

# A second Cloudflare account, stored under a label
fmx ssl dns-config cloudflare --name client-zones --api-token OTHER_TOKEN

# Inspect what is stored (secrets masked, writes nothing)
fmx ssl dns-config cloudflare --show

# Drop a stored credential set
fmx ssl dns-config cloudflare --remove --name client-zones
```

Without `--name`, the credentials land under the label `cloudflare`: in `[ssl.dns_providers.cloudflare]` of `~/frappe/fm_config.toml` globally, or of that bench's `bench_config.toml` when you pass a bench name, and the bench entry wins over the global one. That label is the default: it is what a certificate uses when it names none.

With `--name`, the credentials land in `[ssl.dns_providers.<label>]` instead, at the global scope or the bench scope depending on whether you passed a bench name, and only a certificate that names that label uses them. Both scopes take the identical table, so a label means the same thing in either file.

Labels are how one bench holds certificates for two separate Cloudflare accounts, or for two least-privilege tokens of the same account. Full field list and resolution order: [DNS providers](../../reference/configuration/security.md#dns-providers).

`--remove` deletes a stored set, and refuses to guess which one when a scope holds more than one:

| Invocation | Effect |
|---|---|
| `--remove --name LABEL` | Deletes that labelled set at the chosen scope, leaves every other label alone |
| `--remove`, exactly one set stored at that scope | Removes it |
| `--remove`, several sets stored at that scope | Refuses and lists them: name the one you meant with `--name` |
| `--remove`, nothing stored at that scope | Warns and changes nothing |

### 3. Issue

```bash
fmx ssl add mybench/example.com --challenge dns01 --test-ca
fmx ssl add mybench/example.com --challenge dns01

# Authenticate this domain against a labelled credential set
fmx ssl add mybench/client.example.com --challenge dns01 --dns-provider client-zones
```

`--dns-provider` records the label on the certificate, so every later renewal reaches for the same account. Omit it and the certificate uses the default pair described above.

The flag applies to DNS-01 only, and `fmx ssl add` resolves the label before it changes anything, so a typo is refused on the spot instead of halfway through issuance. A label stored at neither scope is an error at renewal too: fmx refuses rather than authenticating against whichever other account happens to be configured.

To see what a domain will actually use, `fmx ssl list mybench` shows a **dns provider** fact on each DNS-01 certificate: `default` for the unlabelled account, the label for a certificate that names one, and `missing` when the label resolves to nothing at either scope. Certificates that do not use DNS-01 omit the fact rather than filling it in.

acme.sh adds `_acme-challenge.example.com`, waits for propagation on its own, validates, then deletes the record. Propagation is usually well under a minute on Cloudflare; if a run fails on a missing TXT record, retry.

fmx also wipes acme.sh's own cached Cloudflare credentials before every issue and renewal, then supplies fresh ones from the label above. That is why rotating a token is just re-saving it with `fmx ssl dns-config cloudflare`: no previous run's copy can shadow the new value (see [Renewals](ssl-renewals.md#renewals)).

### 4. Wildcard certificates

DNS-01 is the only challenge type that can cover a wildcard. The wildcard has to be a configured domain of the bench first:

```bash
fmx domain add mybench '*.example.com'
fmx ssl add 'mybench/*.example.com' --challenge dns01
```

!!! note
    A wildcard certificate does not cover the apex. If you serve both `example.com` and `www.example.com`, issue a certificate for each name.

### 5. CNAME delegation

If your zone lives outside Cloudflare, delegate only the challenge record. `--cname` takes the **delegated zone**, not the full record name: fmx passes it to acme.sh as `--challenge-alias`, and acme.sh writes into `_acme-challenge.<delegated zone>`.

Add this to your primary DNS:

```
_acme-challenge.example.com. CNAME _acme-challenge.acme.example.net.
```

Then issue against the delegated zone, whose credentials are the ones that must be saved with `fmx ssl dns-config`:

```bash
fmx ssl add mybench/example.com --challenge dns01 --cname acme.example.net
```

This runs no pre-check on the CNAME: `--skip-dns-check` and `--wait-for-dns` apply only to [standalone mode](ssl-topology.md#standalone-mode). A bench-mode add here commits to the real ACME attempt the moment you run it, so verify the record yourself first, or rehearse against staging with `--test-ca`.

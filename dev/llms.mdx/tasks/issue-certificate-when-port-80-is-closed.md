# Issuing a certificate when port 80 is closed (/tasks/issue-certificate-when-port-80-is-closed)

Issue through Cloudflare instead of port 80, no inbound connection required:

```bash
fmx ssl dns-config cloudflare --api-token YOUR_TOKEN
fmx ssl add mybench/example.com --challenge dns01 --test-ca
fmx ssl add mybench/example.com --challenge dns01
```

Check it the same way as any certificate:

```bash
fmx ssl list mybench
curl -I https://example.com
```

`fmx ssl list mybench` shows a **dns provider** fact on each DNS-01 certificate: `default` for the unlabelled account, a label for a certificate that names one, and `missing` when the label resolves to nothing at either scope.

## Before you start [#before-you-start]

- The domain is already configured on the bench, same as any certificate: `fmx domain add mybench example.com` first if it is an alias. See [Issuing a certificate](/tasks/issue-https-certificate#before-you-start).
- Cloudflare manages the DNS zone for the domain.
- You have a Cloudflare API Token scoped to **Zone > DNS > Edit** for that zone.

### Create a Cloudflare API Token [#create-a-cloudflare-api-token]

1. Go to [https://dash.cloudflare.com/profile/api-tokens](https://dash.cloudflare.com/profile/api-tokens)
2. **Create Token**, then use the **Edit zone DNS** template, which grants exactly **Zone > DNS > Edit**
3. Restrict **Zone Resources** to the zones you issue for, and copy the token before leaving the page

<Callout type="info" title="API Token, not Global API Key">
The Global API Key grants full account access and cannot be scoped. fmx accepts it (`--api-key` together with `--email`) but the token is the safer credential and needs no email.
</Callout>

## Saving more than one credential set [#saving-more-than-one-credential-set]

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

Without `--name`, credentials land under the label `cloudflare` and are the default a certificate uses when it names none. With `--name`, they land under that label instead, and only a certificate naming it uses them. Full field list and resolution order: [DNS providers](/lookup/configuration/security#dns-providers).

`--remove` refuses to guess which set when a scope holds more than one:

| Invocation | Effect |
|---|---|
| `--remove --name LABEL` | Deletes that labelled set at the chosen scope, leaves every other label alone |
| `--remove`, exactly one set stored at that scope | Removes it |
| `--remove`, several sets stored at that scope | Refuses and lists them: name the one you meant with `--name` |
| `--remove`, nothing stored at that scope | Warns and changes nothing |

```bash
# Authenticate this domain against a labelled credential set
fmx ssl add mybench/client.example.com --challenge dns01 --dns-provider client-zones
```

`--dns-provider` records the label on the certificate, so every later renewal reaches for the same account. `fmx ssl add` resolves the label before it changes anything, so a typo is refused on the spot instead of halfway through issuance.

<Callout type="warn" title="Credentials sit in plain text">
Cloudflare credentials sit in plain text under `[ssl.dns_providers]`: globally in `~/frappe/fm_config.toml`, per bench in that bench's `bench_config.toml`. Restrict permissions with `chmod 600 ~/frappe/fm_config.toml`. A per-zone API Token can be revoked in isolation; the Global API Key cannot.
</Callout>

## Wildcard certificates [#wildcard-certificates]

DNS-01 is the only challenge type that can cover a wildcard. The wildcard has to be a configured domain of the bench first:

```bash
fmx domain add mybench '*.example.com'
fmx ssl add 'mybench/*.example.com' --challenge dns01
```

<Callout type="info">
A wildcard certificate does not cover the apex. If you serve both `example.com` and `www.example.com`, issue a certificate for each name.
</Callout>

## CNAME delegation [#cname-delegation]

If your zone lives outside Cloudflare, delegate only the challenge record. `--cname` takes the **delegated zone**, not the full record name: fmx passes it to acme.sh as `--challenge-alias`, and acme.sh writes into `_acme-challenge.<delegated zone>`.

Add this to your primary DNS:

```
_acme-challenge.example.com. CNAME _acme-challenge.acme.example.net.
```

Then issue against the delegated zone, whose credentials are the ones saved with `fmx ssl dns-config`:

```bash
fmx ssl add mybench/example.com --challenge dns01 --cname acme.example.net
```

Before any ACME call, fmx checks the delegation chain itself: `_acme-challenge.example.com` must CNAME to exactly `_acme-challenge.acme.example.net`, with the `_acme-challenge.` prefix on **both** sides. Pointing the record at the bare delegate is the mistake everyone makes: it passes a glance, and the CA then burns an authorization before failing on a missing TXT record. A broken chain refuses up front instead:

```
DNS validation failed: _acme-challenge.example.com does not CNAME to _acme-challenge.acme.example.net (it points to acme.example.net). Create that CNAME, or re-run with --skip-dns-check to let the CA try anyway.
```

A correct chain prints nothing and the issuance follows at once. `--skip-dns-check` sends the CA in without the pre-check; `--wait-for-dns` polls a freshly created record for up to 5 minutes before giving up. Both work here exactly as in [standalone mode](/tasks/secure-a-domain-for-a-non-bench-container), and both still refuse on a bench issuance without `--cname`, where there is no delegation to check or wait for.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| acme.sh reports the TXT record is missing | The Cloudflare API call did not take effect, or a stale record from a failed run is still in the zone | Delete leftover `_acme-challenge.example.com` TXT records in the Cloudflare dashboard, then retry |
| Cloudflare rejects the request | Token lacks **Zone > DNS > Edit**, or was scoped to a different zone | Recreate the token from the **Edit zone DNS** template and re-save it |
| `Failed to get DNS credentials` | No credentials stored for this bench or globally | `fmx ssl dns-config cloudflare --show` to confirm, then re-save |
| Delegation validation fails with `--cname` | The `_acme-challenge` CNAME is missing or points at the wrong target | Expected target is `_acme-challenge.<value of --cname>`; fix the record |
| `DNS provider 'acct-b' is not configured` | The certificate's `dns_provider` label is stored at neither bench nor global scope | `fmx ssl dns-config cloudflare --show` lists every label it can see; store the missing one with `--name acct-b`, or re-issue against a label that exists |

acme.sh adds `_acme-challenge.example.com`, waits for propagation on its own, validates, then deletes the record. Propagation is usually well under a minute on Cloudflare; if a run fails on a missing TXT record, retry.

fmx also wipes acme.sh's own cached Cloudflare credentials before every issue and renewal, then supplies fresh ones from the label above. That is why rotating a token is just re-saving it with `fmx ssl dns-config cloudflare`: no previous run's copy can shadow the new value.

See [Issuing a certificate](/tasks/issue-https-certificate) for the HTTP-01 default and what `fmx ssl add` does in every mode.
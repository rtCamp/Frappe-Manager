# `fmx domain`

Manage a bench's alias domains.

**Usage**:

```console
$ fmx domain COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx domain add`](#fmx-domain-add) | Add alias domains to a bench's site. |
| [`fmx domain remove`](#fmx-domain-remove) | Remove an alias domain from whichever site of the bench serves it. |
| [`fmx domain list`](#fmx-domain-list) | List every site's primary domain and its alias domains, one per line. |

## `fmx domain add`

Add alias domains to a bench's site.

A bare BENCH attaches the aliases to its primary site; name a site with BENCH/SITE when the bench serves more than one. 'all' is refused here -- an alias belongs to one site.

The address is the SITE you are adding to, and the domains follow as arguments, because they do not exist yet to be named. Removal is the mirror: fmx domain remove BENCH/DOMAIN takes the domain itself.

No certificate is issued for a new alias; run fmx ssl add BENCH/DOMAIN afterwards.

**Usage**:

```console
$ fmx domain add BENCH(/SITE) DOMAIN... [OPTIONS]
```

**Arguments**:

* `BENCH(/SITE)`: Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
* `DOMAIN...`: Alias domains to add to the site, e.g. www.example.com api.example.com.

**Options**:

* `--allow-domain-conflicts`: Skip the uniqueness check against every other bench's domains.  [default: false]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Add an alias domain to a bench's primary site

No certificate is issued yet; run fmx ssl add afterwards.

```bash
fmx domain add mybench www.example.com
```

#### Add several aliases in one call

```bash
fmx domain add mybench www.example.com api.example.com
```

#### Add an alias to one site of a multi-site bench

```bash
fmx domain add mybench/shop.example.com www.shop.example.com
```

#### Add a domain another bench already serves, deliberately

```bash
fmx domain add mybench shared.example.com --allow-domain-conflicts
```

## `fmx domain remove`

Remove an alias domain from whichever site of the bench serves it.

Takes the DOMAIN you are removing, not the site it belongs to: fmx looks up which site serves it. That is the mirror of fmx domain add, which takes the SITE you are adding to, because the domain does not exist yet to be named. Same rule as fmx ssl remove BENCH/DOMAIN.

**Usage**:

```console
$ fmx domain remove BENCH(/DOMAIN) [OPTIONS]
```

**Arguments**:

* `BENCH(/DOMAIN)`: Bench, or BENCH/DOMAIN to reach one hostname it serves. Without a domain part, the bench's primary site is used.

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Remove an alias from a bench

Drops the alias from the bench's served domains and from the proxy; the bench's own mybench.localhost is not an alias and cannot be removed this way.

```bash
fmx domain remove mybench/www.example.com
```

#### Name the domain, not just the bench

Naming the bench alone is refused with 'needs a domain: use BENCH/DOMAIN' -- the address has to say which alias to drop, the same shape fmx ssl remove takes.

```bash
fmx domain remove mybench/www.example.com --json
```

## `fmx domain list`

List every site's primary domain and its alias domains, one per line.

Output is plain lines rather than a table, so a hostname can be copied out of it intact.

**Usage**:

```console
$ fmx domain list BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on. Omit to pick from the benches you have.

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### List a bench's domains

Every hostname the bench answers on: its own site domains and any alias added with fmx domain add, and which of them carries a certificate.

```bash
fmx domain list mybench
```

#### See which site is primary, as data

primary is false on every row when none of the bench's recorded sites is named after the bench -- the state a migrated multi-site bench can land in -- and that means fmx cannot tell which is primary, not that none exists.

```bash
fmx domain list mybench --json
```

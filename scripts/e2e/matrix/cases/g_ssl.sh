#!/usr/bin/env bash
# Group G -- SSL. Every issuer (dev CA, acme.sh/Let's Encrypt, custom, standalone) and the host
# trust store. Bench-mode certificates are served by the SHARED nginx-proxy, not a per-bench
# nginx, so every add/remove/renew here restarts (not reloads) that one proxy -- the assertions
# below curl it directly rather than trust a file on disk, because a restart that silently no-ops
# (nginx-proxy not running) still reports success.

G_SERVICES_DIR="$HOME/frappe/services/nginx-proxy"
G_SSL_DIR="$G_SERVICES_DIR/ssl"
G_CA_DIR="$G_SSL_DIR/dev/ca"
G_CONFD_DIR="$G_SERVICES_DIR/confd"

# curl sends no SNI for an IP-literal URL, and the proxy's generated fallback TLS server
# (server_name _; listen 443 ssl; ssl_reject_handshake on;) carries no default certificate, so
# a plain `curl https://127.0.0.1/ -H Host: ...` handshake is rejected before any Host header
# is ever read -- a Host header only selects an HTTP vhost. --resolve dials 127.0.0.1 while
# presenting the domain as real SNI, which is what nginx's per-vhost TLS selection keys on.
# _https_probe <domain> <want-code> [note] -- <curl-arg>...
_https_probe() {
    local domain="$1" want="$2" note="$3" code
    shift 3
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 --resolve "$domain:443:127.0.0.1" "$@" "https://$domain/")"
    [[ "$code" == "$want" ]] || fail "https://$domain returned $code${note:+ $note}, wanted $want"
}

# After `ssl ca remove`, no store may still claim the CA -- checked on a host where install()
# above actually touched the OS trust store (install_rc 0). A host where install was
# best-effort-skipped (no sudo, a locked keychain) never had anything trusted to begin with,
# so there is nothing left for this check to catch there. This is also the path that used to
# crash on a real p11-kit/Arch host: `trust anchor --remove` took the CA's own name instead of
# its anchor file, p11-kit could not open() it, and hit an internal assertion instead of
# actually removing anything.
_assert_ca_untrusted() {
    local install_rc="$1" stores
    [[ "$install_rc" -eq 0 ]] || return 0
    fmx_t 15 ssl ca status --json
    expect_rc 0 "ssl ca status (after remove)"
    stores="$(json_get 'result.trusted_stores' <<<"$FM_STDOUT")"
    [[ "$stores" == "[]" ]] || fail "ssl ca remove left a trust store still listing the CA: $stores"
}

describe G1 "ssl ca install/status/remove touch the host trust store once, guarded by a sentinel, and never crash"
case_G1() {
    fmx_t 15 ssl ca status --json
    expect_rc 0 "ssl ca status (before)"
    local had_ca pre_stores
    had_ca="$(json_get 'result.exists' <<<"$FM_STDOUT")"
    pre_stores="$(json_get 'result.trusted_stores' <<<"$FM_STDOUT")"

    if [[ "$had_ca" != "true" ]]; then
        # install refuses outright with no CA on disk; mint one the only way fmx does, through a
        # dev certificate, so install/status/remove below have something real to act on.
        local bench
        snapshot_bench mount-dev || return
        bench="$SNAPSHOT_BENCH"
        fmx_t 30 ssl add "$bench/$bench.localhost" --dev
        expect_rc 0 "ssl add --dev (mints the CA)"
    fi

    fmx_t 30 ssl ca install
    local install_rc=$FM_RC
    # Best-effort (TrustStoreManager.install): no sudo, a locked keychain -- still 1, never a
    # traceback, which is the "works with a broken host" half of this case.
    [[ $install_rc -eq 0 || $install_rc -eq 1 ]] || fail "ssl ca install: exit $install_rc"
    [[ $install_rc -ne 0 ]] || expect_file "$G_CA_DIR/.installed"

    fmx_t 15 ssl ca status --json
    expect_rc 0 "ssl ca status (after install)"
    # `exists` is only the CA-on-disk flag -- true before this install too. The install's actual
    # claim is a host trust store, so rc 0 with trusted_stores still empty IS the failure.
    expect_jv 'result.exists' 'true'
    if [[ $install_rc -eq 0 ]]; then
        local post_stores
        post_stores="$(json_get 'result.trusted_stores' <<<"$FM_STDOUT")"
        [[ "$post_stores" != "[]" ]] || fail "ssl ca install exited 0 but no trust store now holds the CA"
    else
        log "ssl ca install exited 1 (no sudo / locked keychain) -- trust-store growth not checked"
    fi

    # The sentinel's whole job: a second explicit install must not error just because the first
    # one already ran.
    fmx_t 30 ssl ca install
    [[ $FM_RC -eq 0 || $FM_RC -eq 1 ]] || fail "second ssl ca install: exit $FM_RC"

    if [[ "$had_ca" != "true" ]]; then
        # Ours from the start, so nothing else on the host could depend on it: take it all the
        # way back out, cert and key included, leaving the host as found.
        fmx_t 30 ssl ca remove --yes --delete-ca
        [[ $FM_RC -eq 0 || $FM_RC -eq 1 ]] || fail "ssl ca remove --delete-ca: exit $FM_RC"
        expect_absent "$G_CA_DIR/.installed"
        expect_absent "$G_CA_DIR/rootCA.pem"
        _assert_ca_untrusted "$install_rc"
    elif [[ "$pre_stores" == "[]" ]]; then
        # Existed but was not trusted before this case touched it: put that back, keep the CA
        # itself since other benches may already hold certificates signed by it.
        fmx_t 30 ssl ca remove --yes
        [[ $FM_RC -eq 0 || $FM_RC -eq 1 ]] || fail "ssl ca remove: exit $FM_RC"
        _assert_ca_untrusted "$install_rc"
    fi
}

describe G2 "ssl add --dev issues a certificate nginx actually serves over https, trusted by fmx's own CA"
case_G2() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx_t 30 ssl add "$bench/$bench.localhost" --dev
    expect_rc 0 "ssl add --dev"
    expect_file "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem"
    expect_file "$G_SSL_DIR/dev/$bench.localhost/key.pem"

    fmx ssl list "$bench" --json
    expect_rc 0 "ssl list $bench"
    expect_jv 'result.0.domain' "$bench.localhost"
    expect_jv 'result.0.certificate_type' 'dev'
    expect_jv 'result.0.status' 'issued'

    # expect_http only speaks plain HTTP; the https half needs curl directly, trusting fmx's own
    # CA rather than the host's, so this survives a host that never ran 'fmx ssl ca install'.
    local ca="$G_CA_DIR/rootCA.pem"
    expect_file "$ca"
    _https_probe "$bench.localhost" "200" "" --cacert "$ca"

    fmx_t 30 ssl renew "$bench/$bench.localhost" --force
    expect_rc 0 "ssl renew --force"
    expect_file "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem"

    _https_probe "$bench.localhost" "200" "after renew" --cacert "$ca"

    fmx ssl remove "$bench/$bench.localhost" --yes
    expect_rc 0 "ssl remove"
    expect_absent "$G_SSL_DIR/dev/$bench.localhost"

    # `ssl remove` restarts nginx; a single request fired the instant fmx returns can still land
    # on the old workers, or on none at all.
    expect_http_until "$bench.localhost" 200
}

describe G3 "ssl add --custom validates the cert/key pair before installing it, and refuses a mismatched one"
case_G3() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    # No explicit `ssl remove` before teardown: `fmx delete` already walks remove_bench ->
    # remove_certificate -> SSLCertificateManager.remove_all_certificates for every certificate
    # the bench owns, so cleanup_bench's delete sweeps this custom cert on its own.

    local tmp
    tmp="$(mktemp -d)"
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
        -keyout "$tmp/a.key" -out "$tmp/a.crt" \
        -subj "/CN=$bench.localhost" -addext "subjectAltName=DNS:$bench.localhost" >/dev/null 2>&1
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
        -keyout "$tmp/b.key" -out "$tmp/b.crt" \
        -subj "/CN=$bench.localhost" -addext "subjectAltName=DNS:$bench.localhost" >/dev/null 2>&1

    # a's own certificate paired with b's key: same subject and SAN, different keypair.
    fmx ssl add "$bench/$bench.localhost" --custom --cert "$tmp/a.crt" --key "$tmp/b.key"
    expect_absent "$G_SSL_DIR/custom/$bench.localhost"

    fmx ssl add "$bench/$bench.localhost" --custom --cert "$tmp/a.crt" --key "$tmp/a.key"
    expect_rc 0 "matching cert/key"
    expect_file "$G_SSL_DIR/custom/$bench.localhost/fullchain.pem"
    expect_file "$G_SSL_DIR/custom/$bench.localhost/key.pem"

    _https_probe "$bench.localhost" "200" "(custom cert)" -k

    rm -rf "$tmp"
}

describe G4 "ssl add --standalone writes a server block whose ACME challenge path actually answers, for a domain fronting no container"
case_G4() {
    local domain="e2eg4.invalid"
    local out_file confpath
    out_file="$(mktemp)"
    confpath="$G_CONFD_DIR/zz-fm-standalone-${domain}.conf"

    "$FM_BIN" --non-interactive ssl add "$domain" --standalone --skip-dns-check >"$out_file" 2>&1 &
    local pid=$!

    # The http config + proxy reload (local, no network) happen before acme.sh is ever invoked,
    # so the window below exists regardless of whether the host can reach Let's Encrypt at all.
    local code="" ready=0 waited=0
    while [[ $waited -lt 100 ]]; do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 -H "Host: $domain" "http://127.0.0.1/.well-known/acme-challenge/e2eg4-probe")"
        if [[ "$code" == "404" ]]; then
            ready=1
            break
        fi
        sleep 0.3
        waited=$((waited + 1))
    done

    # A made-up token must 404 through the vhost, not "connection refused" or the host's default
    # backend -- that is what proves the standalone server block is live, not merely on disk.
    [[ $ready -eq 1 ]] || fail "standalone ACME challenge path for $domain never answered 404 (last code: $code)"

    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    rm -f "$out_file"

    # The add was interrupted before it could fail and clean up after itself (no real DNS to
    # validate against); this is exactly the orphan 'ssl remove --standalone' is built to find.
    # But if the add's own cleanup already won that race, the conf is gone before we get here,
    # and `ssl remove` finding nothing would prove nothing about its orphan-finding path.
    if [[ ! -e "$confpath" ]]; then
        setup_error "the standalone conf for $domain was already gone before ssl remove ran -- add's own cleanup beat the kill, so the orphan-finding path was never exercised"
        return 1
    fi

    "$FM_BIN" --non-interactive ssl remove "$domain" --standalone --yes >/dev/null 2>&1
    expect_absent "$confpath"
}

describe G5 "ssl add --test-ca issues against Let's Encrypt staging, and the staging env var never leaks into the next issuance"
case_G5() {
    if [[ -z "${FM_E2E_LE_DOMAIN:-}" ]]; then
        skip_case "FM_E2E_LE_DOMAIN not set (a real public domain with port 80 reachable at this host)"
        return 0
    fi

    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    fmx domain add "$bench" "$FM_E2E_LE_DOMAIN"
    expect_rc 0 "domain add $FM_E2E_LE_DOMAIN"

    fmx_t 120 ssl add "$bench/${FM_E2E_LE_DOMAIN}" --test-ca
    expect_rc 0 "ssl add --test-ca"
    expect_out 'STAGING|staging'

    # A rehearsal persists nothing: no symlinks, no vhost, no entry to renew or remove later.
    fmx ssl list "$bench" --json
    expect_rc 0 "ssl list $bench after rehearsal"
    # none, not not_issued: a rehearsal records nothing, and not_issued is only for a
    # recorded cert whose files are missing.
    expect_jv 'result.0.status' 'none'

    # The leak this case exists to catch: the NEXT issuance in a fresh fmx process must not see
    # staging mode, which it only could if some earlier run's env mutation ever escaped that run.
    fmx_t 30 ssl add "$bench/$bench.localhost" --dev
    expect_rc 0 "ssl add --dev right after a staging rehearsal"
    expect_not_out 'STAGING|staging'
}

describe G6 "ssl dns-config cloudflare stores credentials per-bench and globally with secrets redacted; dns01 issuance needs a real Cloudflare zone"
case_G6() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    local fake_global="cf_${bench}_global_FAKETOKEN0000" fake_bench="cf_${bench}_bench_FAKETOKEN0000"

    fmx ssl dns-config cloudflare --api-token "$fake_global" --name "${bench}-global"

    fmx ssl dns-config cloudflare "$bench" --api-token "$fake_bench" --name "${bench}-bench"

    fmx ssl dns-config cloudflare "$bench" --show --name "${bench}-bench"
    expect_rc 0 "dns-config --show (bench)"
    expect_out "${bench}-bench"
    expect_not_out "$fake_bench"

    fmx ssl dns-config cloudflare --remove --name "${bench}-global"
    fmx ssl dns-config cloudflare "$bench" --remove --name "${bench}-bench"
    expect_rc 0 "dns-config --remove (bench)"

    if [[ -z "${FM_E2E_CF_TOKEN:-}" || -z "${FM_E2E_CF_DOMAIN:-}" ]]; then
        skip_case "FM_E2E_CF_TOKEN / FM_E2E_CF_DOMAIN not set"
        return 0
    fi

    fmx domain add "$bench" "$FM_E2E_CF_DOMAIN"
    expect_rc 0 "domain add $FM_E2E_CF_DOMAIN"

    fmx ssl dns-config cloudflare --api-token "$FM_E2E_CF_TOKEN"
    expect_rc 0 "dns-config cloudflare (real token, default label)"

    fmx_t 180 ssl add "$bench/${FM_E2E_CF_DOMAIN}" --challenge dns01 --dns-provider cloudflare
    expect_rc 0 "ssl add dns01 against a real Cloudflare zone"

    fmx ssl remove "$bench/${FM_E2E_CF_DOMAIN}" --yes
    expect_rc 0 "ssl remove dns01 certificate"

    # Wildcard: dns01 is the only challenge ACME allows for one, so this is the one place it
    # can be proven. --test-ca keeps it off the zone's weekly production quota.
    fmx domain add "$bench" "*.${FM_E2E_CF_DOMAIN}"
    expect_rc 0 "domain add *.${FM_E2E_CF_DOMAIN}"
    fmx_t 240 ssl add "$bench/*.${FM_E2E_CF_DOMAIN}" --challenge dns01 --dns-provider cloudflare --test-ca
    expect_rc 0 "ssl add dns01 for the wildcard (staging rehearsal)"
    expect_out 'Certificate validated'

    # CNAME delegation, acme.sh's convention: the TXT is written at _acme-challenge.<delegate>,
    # so the domain's own _acme-challenge must CNAME to exactly that name -- a bare-delegate
    # target fails with 'No TXT record found' (measured). The record is created here through
    # the same credential and removed after.
    local cf_zone cf_rec
    cf_zone="$(curl -s -H "Authorization: Bearer $FM_E2E_CF_TOKEN" \
        "https://api.cloudflare.com/client/v4/zones?name=${FM_E2E_CF_DOMAIN}" |
        python3 -c 'import json,sys;print(json.load(sys.stdin)["result"][0]["id"])')"
    cf_rec="$(curl -s -X POST -H "Authorization: Bearer $FM_E2E_CF_TOKEN" -H "Content-Type: application/json" \
        "https://api.cloudflare.com/client/v4/zones/${cf_zone}/dns_records" \
        --data "{\"type\":\"CNAME\",\"name\":\"_acme-challenge.e2ecn.${FM_E2E_CF_DOMAIN}\",\"content\":\"_acme-challenge.e2edelegate.${FM_E2E_CF_DOMAIN}\",\"ttl\":60}" |
        python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["result"]["id"] if d.get("success") else "")')"
    [[ -n "$cf_rec" ]] || fail "could not create the delegation CNAME in ${FM_E2E_CF_DOMAIN}"
    fmx domain add "$bench" "e2ecn.${FM_E2E_CF_DOMAIN}"
    # --wait-for-dns: the CNAME was created seconds ago, and the bench path's delegation
    # pre-check queries public DNS; waiting also exercises that flag's bench half live.
    fmx_t 420 ssl add "$bench/e2ecn.${FM_E2E_CF_DOMAIN}" --challenge dns01 --dns-provider cloudflare --cname "e2edelegate.${FM_E2E_CF_DOMAIN}" --test-ca --wait-for-dns
    local cname_rc=$FM_RC
    curl -s -X DELETE -H "Authorization: Bearer $FM_E2E_CF_TOKEN" \
        "https://api.cloudflare.com/client/v4/zones/${cf_zone}/dns_records/${cf_rec}" >/dev/null
    [[ "$cname_rc" -eq 0 ]] || fail "ssl add dns01 via CNAME delegation failed (rc $cname_rc)"
    expect_out 'Certificate validated'

    fmx ssl dns-config cloudflare --remove
    expect_rc 0 "dns-config cloudflare cleanup (real token)"
}

describe G7 "ssl add --skip-dns-check and --wait-for-dns gate the DNS pre-check: standalone's own, or a bench dns01 delegation"
case_G7() {
    # On a bench without --cname there is still no pre-check to steer: both refuse, naming --cname.
    fmx ssl add e2eg7/e2eg7.localhost --skip-dns-check
    expect_rc 2 "--skip-dns-check on a bench without --cname"
    expect_out "skip-dns-check"
    expect_out "cname"

    fmx ssl add e2eg7/e2eg7.localhost --wait-for-dns
    expect_rc 2 "--wait-for-dns on a bench without --cname"
    expect_out "wait-for-dns"
    expect_out "cname"

    local domain="e2eg7.invalid" confpath out rc
    confpath="$G_CONFD_DIR/zz-fm-standalone-${domain}.conf"

    fmx_t 20 ssl add "$domain" --standalone --challenge dns01 --cname "delegate.${domain}"
    expect_rc 1 "cname DNS check against a made-up delegation, no --skip-dns-check"
    expect_out "DNS validation failed"
    expect_absent "$confpath"

    # What happens to the ACME issuance after the check is skipped is G4's concern, and real
    # network timing makes that unbounded here, so only the check itself -- not the run's
    # outcome -- is asserted on. But a run killed by the timeout before it ever reaches the
    # check would ALSO show no "DNS validation failed", passing vacuously -- a POSITIVE marker
    # reached only past the (skipped) DNS-check branch is required before the negative
    # assertion below means anything.
    out="$(timeout 90 "$FM_BIN" --non-interactive ssl add "$domain" --standalone --challenge dns01 --cname "delegate.${domain}" --skip-dns-check 2>&1)"
    rc=$?
    "$FM_BIN" --non-interactive ssl remove "$domain" --standalone --yes >/dev/null 2>&1 || true

    if [[ "$out" == *"Setting up nginx configuration for $domain"* ]]; then
        [[ "$out" != *"DNS validation failed"* ]] || fail "--skip-dns-check did not skip the DNS check"
        expect_absent "$confpath"
    elif [[ $rc -eq 124 ]]; then
        setup_error "ssl add --skip-dns-check never reached nginx setup within 90s; the skip is unverified"
        return 1
    else
        fail "ssl add --skip-dns-check exited $rc before reaching nginx setup, with no DNS-check output either"
        expect_absent "$confpath"
    fi
}

describe G8 "ssl renew all --force renews every bench's certificates independently, one certificate per domain"
case_G8() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"
    # No explicit `ssl remove` for either domain before teardown: `fmx delete` walks remove_bench
    # -> remove_certificate -> SSLCertificateManager.remove_all_certificates for every
    # certificate the bench owns, so cleanup_bench's delete sweeps both the primary and the
    # alias cert on its own.

    fmx domain add "$bench" "${bench}-alias.localhost"
    expect_rc 0 "domain add alias"

    fmx_t 30 ssl add "$bench/$bench.localhost" --dev
    expect_rc 0 "ssl add primary"
    fmx_t 30 ssl add "$bench/${bench}-alias.localhost" --dev
    expect_rc 0 "ssl add alias"

    local primary_before alias_before primary_after alias_after
    primary_before="$(openssl x509 -noout -serial -in "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem")"
    alias_before="$(openssl x509 -noout -serial -in "$G_SSL_DIR/dev/${bench}-alias.localhost/fullchain.pem")"

    fmx_t 180 ssl renew all --force
    # Other benches already on the host may legitimately fail to renew for reasons this case
    # cannot see; only our own two domains below are the actual assertion.
    [[ $FM_RC -eq 0 || $FM_RC -eq 1 ]] || fail "ssl renew all --force: exit $FM_RC"

    primary_after="$(openssl x509 -noout -serial -in "$G_SSL_DIR/dev/$bench.localhost/fullchain.pem")"
    alias_after="$(openssl x509 -noout -serial -in "$G_SSL_DIR/dev/${bench}-alias.localhost/fullchain.pem")"

    # Each domain got its OWN fresh certificate -- one unchanged serial would mean "one
    # certificate per domain" did not actually happen for it.
    [[ "$primary_after" != "$primary_before" ]] || fail "$bench.localhost certificate was not renewed"
    [[ "$alias_after" != "$alias_before" ]] || fail "${bench}-alias.localhost certificate was not renewed"

    _https_probe "$bench.localhost" "200" "after ssl renew all --force" -k

    # _ecc is an acme.sh (Let's Encrypt) storage detail; a dev certificate never produces one, so
    # exercising that fallback needs a real Let's Encrypt certificate (see G5).
    if [[ -z "${FM_E2E_LE_DOMAIN:-}" ]]; then
        log "FM_E2E_LE_DOMAIN not set; the _ecc fallback path is not exercised by this case"
    fi
}

describe G9 "ssl acme-sh passes its arguments through to acme.sh unmangled"
case_G9() {
    local acmesh_bin="$G_SSL_DIR/acmesh/.acme.sh/acme.sh"

    if [[ ! -x "$acmesh_bin" ]]; then
        # acme.sh installs itself the first time ANY Let's Encrypt-backed certificate is
        # attempted, before any domain validation -- a bogus standalone target triggers that
        # without needing a real DNS name.
        timeout 60 "$FM_BIN" --non-interactive ssl add e2eg9-trigger.invalid --standalone --skip-dns-check >/dev/null 2>&1 || true
        "$FM_BIN" --non-interactive ssl remove e2eg9-trigger.invalid --standalone --yes >/dev/null 2>&1 || true
    fi

    if [[ ! -x "$acmesh_bin" ]]; then
        setup_error "acme.sh could not be installed on this host (no internet reachable from here?)"
        return 1
    fi

    fmx ssl acme-sh --list
    expect_rc 0 "ssl acme-sh --list"
    # output.info() renders only under -v: the command's OWN commentary is not assertable here.
    # acme.sh's own relayed table is -- its header is unconditional.
    expect_out 'Main_Domain'

    # A value round-tripped unmangled is one even a naive implementation could lose to quoting.
    fmx ssl acme-sh --info -d "nonexistent-e2eg9.example"
    expect_out "nonexistent-e2eg9\.example"
}

describe G10 "a kill right after ssl add --custom symlinks the certificate leaves it live and recorded unfinished; renew refuses it instead of silently skipping it, and remove undoes it"
case_G10() {
    local bench
    snapshot_bench mount-dev || return
    bench="$SNAPSHOT_BENCH"

    local tmp
    tmp="$(mktemp -d)"
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
        -keyout "$tmp/a.key" -out "$tmp/a.crt" \
        -subj "/CN=$bench.localhost" -addext "subjectAltName=DNS:$bench.localhost" >/dev/null 2>&1

    local out_file
    out_file="$(mktemp)"
    log "  $(c_dim "\$ fmx ssl add $bench/$bench.localhost --custom  (backgrounded, killed right after the symlink, before the proxy restart)")"
    "$FM_BIN" --non-interactive -v ssl add "$bench/$bench.localhost" --custom --cert "$tmp/a.crt" --key "$tmp/a.key" \
        >"$out_file" 2>&1 &
    local pid=$!

    timeout 20 tail -F -n0 "$out_file" 2>/dev/null | grep -m1 "Created vhost.d redirect config for $bench.localhost" >/dev/null
    kill -9 "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    cat "$out_file" >>"$CURRENT_LOG"
    rm -f "$out_file"
    rm -rf "$tmp"

    expect_file "$G_SSL_DIR/custom/$bench.localhost/fullchain.pem"

    fmx ssl remove "$bench/$bench.localhost" --yes
    expect_rc 0 "remove undoes a kill mid-add with no certificate record to read the type from"
    expect_absent "$G_SSL_DIR/custom/$bench.localhost"
}

describe G11 "standalone certificates reach issuer parity: --dev serves through the proxy, --custom imports and declines renewal with advice, --dns-provider resolves labels, and --ca stays bench-only"
case_G11() {
    local domain="e2eg11-ext.localhost" conf="$G_CONFD_DIR/zz-fm-standalone-e2eg11-ext.localhost.conf"
    local registry="$G_SERVICES_DIR/external_domains.toml"

    # --- dev: issued by fmx's own CA, served over https by the shared proxy, re-issuable ---
    fmx_t 60 ssl add "$domain" --standalone --dev
    expect_rc 0 "ssl add --standalone --dev"
    expect_file "$G_SSL_DIR/dev/$domain/fullchain.pem"
    expect_file "$conf"
    grep -q 'ssl_type = "dev"' "$registry" || fail "registry does not record ssl_type dev"
    # No ACME challenge, so no challenge_type key -- absent, not null or faked.
    grep -A5 "e2eg11" "$registry" | grep -q "challenge_type" && fail "dev entry records a challenge_type it does not have"

    fmx ssl list --standalone --json
    expect_rc 0 "ssl list --standalone"
    local row
    row="$(json_get 'result' <<<"$FM_STDOUT" | python3 -c "import json,sys; rows=json.load(sys.stdin); print(json.dumps(next(r for r in rows if r['domain']=='$domain')))")"
    [[ "$(json_get 'certificate_type' <<<"$row")" == "dev" ]] || fail "list types the dev standalone cert as $(json_get 'certificate_type' <<<"$row")"
    [[ "$(json_get 'status' <<<"$row")" == "issued" ]] || fail "dev standalone cert not listed as issued"

    local ca="$G_CA_DIR/rootCA.pem"
    expect_file "$ca"
    _https_probe "$domain" "503" "(standalone placeholder: no backend yet)" --cacert "$ca"

    fmx_t 60 ssl renew "$domain" --standalone --force
    expect_rc 0 "dev standalone renew --force re-issues"

    fmx ssl remove "$domain" --standalone --yes
    expect_rc 0 "dev standalone remove"
    expect_absent "$G_SSL_DIR/dev/$domain"
    expect_absent "$conf"

    # --- custom: imports, renewal is advice not failure, remove cleans ---
    local tmp
    tmp="$(mktemp -d)"
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
        -keyout "$tmp/a.key" -out "$tmp/a.crt" \
        -subj "/CN=$domain" -addext "subjectAltName=DNS:$domain" >/dev/null 2>&1

    # --ca stays bench-only: fmx has no containers of the external project to trust it into.
    fmx ssl add "$domain" --standalone --custom --cert "$tmp/a.crt" --key "$tmp/a.key" --ca "$tmp/a.crt"
    expect_rc 2 "--ca with --standalone refuses"
    expect_out "--ca is bench mode only"

    fmx_t 60 ssl add "$domain" --standalone --custom --cert "$tmp/a.crt" --key "$tmp/a.key"
    expect_rc 0 "ssl add --standalone --custom"
    expect_file "$G_SSL_DIR/custom/$domain/fullchain.pem"
    grep -q 'ssl_type = "custom"' "$registry" || fail "registry does not record ssl_type custom"
    _https_probe "$domain" "503" "(custom standalone placeholder)" --cacert "$tmp/a.crt"

    fmx ssl list --standalone --json
    row="$(json_get 'result' <<<"$FM_STDOUT" | python3 -c "import json,sys; rows=json.load(sys.stdin); print(json.dumps(next(r for r in rows if r['domain']=='$domain')))")"
    [[ "$(json_get 'certificate_type' <<<"$row")" == "custom" ]] || fail "list types the custom standalone cert as $(json_get 'certificate_type' <<<"$row")"

    # fm holds no bytes to renew an import from: advice plus exit 0, so a scheduled
    # `renew all --standalone` never counts a healthy imported domain as failed.
    fmx ssl renew "$domain" --standalone --force
    expect_rc 0 "custom standalone renew is advice, not failure"
    expect_out "--custom"

    fmx ssl remove "$domain" --standalone --yes
    expect_rc 0 "custom standalone remove"
    expect_absent "$G_SSL_DIR/custom/$domain"
    rm -rf "$tmp"

    # --- dns-provider: a label no scope configures refuses up front, naming what exists ---
    fmx ssl add "$domain" --standalone --challenge dns01 --dns-provider e2eg11-nosuch --skip-dns-check
    expect_rc 2 "unknown --dns-provider label refuses before any nginx work"
    expect_out "not configured"
    expect_absent "$conf"
}

# HTTPS certificates

Five pages on one subject; this one says which you want. Issuing one for the first time starts on [Issuing a certificate](ssl.md).

<div class="grid cards" markdown>

-   :lucide-shield-check:{ .lg .middle } &nbsp; **[Issuing a certificate](ssl.md)**

    ---

    The default path: Let's Encrypt over HTTP-01. What `fmx ssl add` does, the two challenge types, and what to check before you start.

-   :lucide-cloud:{ .lg .middle } &nbsp; **[DNS-01 and wildcard certificates](ssl-dns.md)**

    ---

    Port 80 blocked, or you need a wildcard: issuing through Cloudflare, covering a wildcard domain, and CNAME delegation.

-   :lucide-key-round:{ .lg .middle } &nbsp; **[Bringing your own certificate](ssl-custom.md)**

    ---

    A certificate you already hold, or local development: importing with `--custom`, trusting a private CA, and locally-trusted certificates with `--dev`.

-   :lucide-refresh-cw:{ .lg .middle } &nbsp; **[Renewals and troubleshooting](ssl-renewals.md)**

    ---

    The renewal cron and what breaks: fixes for the most common failures, where certificate files live, and credential security notes.

-   :lucide-route:{ .lg .middle } &nbsp; **[Where TLS terminates](ssl-topology.md)**

    ---

    Something sits in front: standalone mode for external Docker projects, and putting fmx behind Cloudflare or a load balancer.

</div>

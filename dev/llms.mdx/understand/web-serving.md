# Web serving and concurrency (/understand/web-serving)

Which process answers a request, and how many it can answer at once, both follow from the bench's [environment](/understand/environments).

## Dev server vs Gunicorn [#dev-server-vs-gunicorn]

`dev` runs Werkzeug with no worker pool and stays down on a crash; `prod` runs Gunicorn, sized for the host, and restarts automatically. See [the full comparison](/understand/environments#quick-comparison).

The dev server trades concurrency for developer experience on purpose: one process with no worker pool means a reload only ever has one thing to restart, at the cost of serving requests one at a time. Switching environments is the only thing that changes which of these runs; see [Environments](/understand/environments).

## Why Gunicorn is sized automatically [#why-gunicorn-is-sized-automatically]

fmx picks a worker count from the host itself rather than a fixed default, roughly one worker per CPU core, capped so each worker has a safe share of RAM, and never fewer than one. Too few workers and requests queue up behind each other; too many and the host runs out of memory before anything else goes wrong. The formula is a starting point tuned for that balance, not a promise it's right for every workload: a bench with an unusual memory profile per request may still need to override it by hand. Workers use a threaded class, so each one additionally serves several concurrent requests rather than one at a time.

Every sizing value can be overridden per bench; see [Gunicorn sizing](/lookup/configuration/bench-basics#gunicorn-sizing) for exactly which `common_site_config.json` key controls which flag.

<Callout type="warn" title="A long request dies at nginx before Gunicorn's own timeout matters">
The bench's own nginx proxies with a fixed timeout well under what Gunicorn is told to tolerate, so a slow request is cut off at that hop regardless of how long Gunicorn would have waited. Raising Gunicorn's own timeout past that ceiling does nothing on its own. Long-running work belongs in a [background job](/understand/background-jobs), not a long request.
</Callout>

## HTTPS and the client's real address [#https-and-the-clients-real-address]

TLS terminates in front of the bench, and the web process never sees the original scheme or the visitor's own address directly; both are restored from headers instead, and Gunicorn's trust in those headers is an all-or-nothing switch once any forwarder is trusted at all. The full mechanism, and the one gap it leaves, lives on [The request path](/understand/request-path#https-and-the-clients-address).

## Customizing the bench's nginx [#customizing-the-benchs-nginx]

fmx renders exactly one file in a bench's nginx config and leaves everything else alone, which is what makes it safe to drop your own directives alongside it rather than templating around fmx's own output. See [Customizing the bench's nginx](/tasks/customize-bench-nginx) for how.

## See also [#see-also]

- [Background jobs and workers](/understand/background-jobs): the other kind of "worker"
- [The request path](/understand/request-path): both nginx hops in full
- [How the pieces fit together](/understand/architecture): containers and networking
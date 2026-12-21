# Environments: dev vs prod (/understand/environments)

Environment decides how the web process runs: `dev` serves through Frappe's auto-reloading dev server, `prod` through Gunicorn. It also sets a few defaults that come bundled with each, restart policy and developer mode. Admin tools are their own create-time default, off either way.

<Callout type="info" title="Runtime comes first">
Environment does not decide where your code lives; that's the [runtime](/understand/runtimes). A `prod` bench can still be fully editable (`mount`), and an immutable `image` bench can run `dev`. Read [How fmx works](/understand) first if you haven't.
</Callout>

Running `dev` on a public server is asking for trouble: it exposes debug tools, runs an unsupervised dev server, and won't come back after a crash.

Switching a bench between environments recreates only its web container; workers, nginx and Redis stay running, so the bench is briefly unavailable during the switch rather than fully down.

## Quick comparison [#quick-comparison]

| | `dev` | `prod` |
|---|---|---|
| **Web server** | Werkzeug, a thread per request | Gunicorn (multi-worker) |
| **Restart on crash** | stays down | restarted automatically |
| **Hot-reload** | assets + Python | disabled |
| **Performance** | slower, for developer experience | sized for load |
| **Use for** | local development | staging, production servers |

## What actually changes [#what-actually-changes]

### 1. The web server process [#1-the-web-server-process]

In `dev`, the web process is `bench serve`, a single Werkzeug process with no worker pool, run alongside an asset-rebuild watcher; neither is restarted if it dies, since a dev server crashing usually just means the code changed under it. See [Web serving and concurrency](/understand/web-serving) for the concurrency comparison against Gunicorn.

In `prod`, the web process is Gunicorn, sized from the host's CPU and RAM, run under a generated wrapper that is also where APM instrumentation gets wired in when enabled.

Gunicorn is started pre-loaded: it imports the application once in the master process before forking workers. That makes a prod restart **not** pick up changed Python in place: the whole web tier goes down for however long the master needs to come back, rather than reloading live. Prod is not a place to edit code; ship changes as a new image, or work against a `dev` bench instead.

### 2. Restart policy [#2-restart-policy]

The Docker restart policy is a setting on the bench, independent of environment, but environment picks its **default at create time**: a `dev` bench's containers stay down after a crash or host reboot, while a `prod` bench's containers come back on their own, on the theory that a dev bench has someone watching it and a prod bench usually doesn't.

Because it's only a default, switching a bench's environment later never changes its restart policy: a bench created as `dev` keeps its original policy even after becoming `prod`, until that policy is changed explicitly. See [the restart-policy reference](/lookup/configuration/bench-basics#restart-policy) for the accepted values.

### 3. Frappe developer mode [#3-frappe-developer-mode]

Developer mode is Frappe's own debug flag, not an fmx concept: unminified assets, full tracebacks in the browser, Python hot-reload. It defaults on in `dev` and off in `prod`, but like restart policy it's only a default, toggleable independently of environment.

The one place that independence breaks is image runtime: turning developer mode *on* is refused there outright, because the code layout DocType authoring needs is baked shut; turning it *off* always succeeds, since it's already off on every image bench. A bench that genuinely wants developer mode on needs to be a mount bench, not a different environment. See [Runtimes](/understand/runtimes).

### 4. Admin tools [#4-admin-tools]

Mailpit (catches outgoing mail) and Adminer (a database web UI) follow their own setting, not the environment: see [Auth and SSL](/lookup/configuration/security#auth) for what guards and gates them by default. Adminer is a full database console routed on the bench's own hostname, and a `dev` bench isn't always a laptop, so fmx doesn't turn it on for you even when you ask for `dev` explicitly. Enabling either is a separate, explicit action, and existing benches keep whatever they were created with regardless of later environment changes. See [Browsing a site's database](/tasks/browsing-a-sites-database) for turning Adminer on.

### 5. Dev packages [#5-dev-packages]

An app can declare dev-only dependencies. Which way they move follows environment the same way developer mode does: a `dev` bench installs them, a `prod` bench removes them to keep its virtualenv lean, but only when asked to sync, not automatically on every switch.

## When to use each [#when-to-use-each]

Use `dev` on your own machine while editing app code and wanting the asset watcher and browser tracebacks. Use `prod` anywhere the bench is reachable by other people: multi-worker serving, containers that come back after a crash or reboot, and no debug surface. A staging server that needs to mirror production load but still show detailed tracebacks is the one case worth running `prod` with developer mode turned on by hand.

## See also [#see-also]

- [Web serving and concurrency](/understand/web-serving): the Gunicorn sizing this environment choice triggers
- [How a switch works](/understand/deploy-pipeline): shipping production code as immutable images
- [Restart policy and admin-tools keys](/lookup/configuration/bench-basics): the exact config values and defaults
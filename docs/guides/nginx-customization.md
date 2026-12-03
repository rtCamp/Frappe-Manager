# Customizing the bench's nginx

Add your own nginx directives, server blocks, or take over a whole domain, without fmx's own render overwriting what you wrote.

## What fmx owns, and what's yours

fmx owns exactly one file in a bench's nginx config: `configs/nginx/conf/conf.d/default.conf`. It is **generated output**, rendered from the bench's recorded sites every time the nginx container boots, so anything you write into it is lost the next time the container starts.

Everything else under `configs/nginx/conf/` is yours and is never touched.

## Add a directive to every site in the bench

You want something like `client_max_body_size`, a custom `add_header`, or a `location` that should apply to every site this bench serves.

1. Create `configs/nginx/conf/custom/<name>.conf` and write the directive into it.
2. Reload nginx: `fmx restart mybench --service nginx`.

This file is included **inside every site's `server` block**, so it takes directives valid there, `client_max_body_size`, `add_header`, a `location`; a `server { ... }` here is a syntax error.

## Add a directive to one site only

Same idea, scoped to a single site.

1. Create `configs/nginx/conf/custom/<site>/<name>.conf`.
2. Reload nginx: `fmx restart mybench --service nginx`.

This file is included only inside that site's `server` block, so a neighbouring site on the same bench never sees it.

## Add your own server, map, or upstream

You want a block nginx only accepts at the `http` level: a whole `server`, a `map`, or an `upstream`.

1. Create `configs/nginx/conf/conf.d/<name>.conf` and write the block into it.
2. Reload nginx: `fmx restart mybench --service nginx`.

This file is included at the **`http` block**, so it takes whole server blocks, not just directives.

## Take over one domain completely

You want one domain served entirely by your own config, with none of fmx's routing, auth, or admin-tools behaviour applied to it.

1. Create `configs/nginx/conf/conf.d/<domain>.server.conf`, named after the domain, with your own complete `server` block inside.
2. Reload nginx: `fmx restart mybench --service nginx`.

Naming the file after a domain **claims** it: fmx leaves that domain out of its own render entirely, no map entry and no server block, so your file is the only thing serving it. Every other domain in the bench keeps being regenerated normally.

`fmx info` lists claimed domains, because a claimed domain no longer follows the bench's own settings (auth, admin tools, maintenance page) and that is easy to forget months later.

## Reloading after a change

Changes take effect when nginx re-reads its config:

- A drop-in under `custom/` or `conf.d/` only needs `fmx restart mybench --service nginx`.
- Claiming or releasing a domain (adding or removing a `.server.conf` file) needs the same command; a new or removed **site** on the bench itself needs a full `fmx restart mybench` so the container is recreated with the new routing.

## If the config fails to load

If a render would produce a config nginx cannot load, fmx keeps the previous one and says so in the container's logs rather than starting with broken routing. If the invalid file turns out to be one of yours, the message says that instead, so `fmx logs mybench` on a bench whose nginx will not start is the first place to look.

---

!!! info "See also"
    - [Web serving and concurrency](../concepts/web-serving.md): the request path these files sit on
    - [`fmx restart`](../commands/restart.md): every restart flag, including `--service`
    - [`fmx info`](../commands/info.md): where claimed domains are listed

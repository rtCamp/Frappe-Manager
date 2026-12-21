# Customizing the bench's nginx (/tasks/customize-bench-nginx)

Drop a directive into every site this bench serves, without fmx's render ever touching it:

```bash
mkdir -p configs/nginx/conf/custom
echo 'client_max_body_size 50m;' > configs/nginx/conf/custom/upload-limit.conf
fmx restart mybench --service nginx
```

Check it took effect:

```bash
# or just try the upload you were raising the limit for
curl -I https://example.com | grep -i nginx
```

fmx owns exactly one file in a bench's nginx config: `configs/nginx/conf/conf.d/default.conf`. It is **generated output**, rendered from the bench's recorded sites every time the nginx container boots, so anything you write into it is lost the next time the container starts. Everything else under `configs/nginx/conf/` is yours and is never touched.

## Scoping to one site instead of the whole bench [#add-a-directive-to-one-site-only]

```bash
mkdir -p configs/nginx/conf/custom/b.example.com
echo 'add_header X-Robots-Tag noindex;' > configs/nginx/conf/custom/b.example.com/robots.conf
fmx restart mybench --service nginx
```

This file is included only inside that site's `server` block, so a neighbouring site on the same bench never sees it. The bench-wide version above is included **inside every site's `server` block**, so both forms take directives valid there (`client_max_body_size`, `add_header`, a `location`); a `server { ... }` in either is a syntax error.

## Adding a whole server, map, or upstream [#add-your-own-server-map-or-upstream]

For a block nginx only accepts at the `http` level:

```bash
echo 'upstream myapp { server 127.0.0.1:9000; }' > configs/nginx/conf/conf.d/myapp.conf
fmx restart mybench --service nginx
```

This file is included at the `http` block, so it takes whole server blocks, not just directives.

## Taking over one domain completely [#take-over-one-domain-completely]

To serve one domain entirely by your own config, with none of fmx's routing, auth, or admin-tools behaviour applied to it, name the file after the domain:

```bash
cat > configs/nginx/conf/conf.d/example.com.server.conf <<'EOF'
server {
    listen 80;
    server_name example.com;
    # your own complete server block
}
EOF
fmx restart mybench --service nginx
```

Naming the file after a domain **claims** it: fmx leaves that domain out of its own render entirely, no map entry and no server block, so your file is the only thing serving it. Every other domain in the bench keeps being regenerated normally. `fmx info` lists claimed domains, because a claimed domain no longer follows the bench's own settings (auth, admin tools, maintenance page) and that is easy to forget months later.

## Before you start [#before-you-start]

A drop-in under `custom/` or `conf.d/` only needs `fmx restart mybench --service nginx` to take effect. Claiming or releasing a domain (adding or removing a `.server.conf` file) needs the same command; a new or removed **site** on the bench itself needs a full `fmx restart mybench` so the container is recreated with the new routing.

---

## If it does not work the first time [#if-the-config-fails-to-load]

If a render would produce a config nginx cannot load, fmx keeps the previous one and says so in the container's logs rather than starting with broken routing. If the invalid file turns out to be one of yours, the message says that instead, so `fmx logs mybench` on a bench whose nginx will not start is the first place to look.

See [`fmx restart`](/lookup/commands/restart) for every restart flag, including `--service`, and [`fmx info`](/lookup/commands/info) for where claimed domains are listed.
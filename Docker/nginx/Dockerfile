# nginx stable on trixie, the same Debian release the bench image pins. Digest, not tag: `latest`
# is rebuilt under an operator with no commit here, so two hosts on the same fm version could run
# different nginx bytes. The digest is an OCI index (amd64 + arm64), which bake-images needs.
FROM nginx:1.31.0-trixie@sha256:800e7c98538c6bf725f5177e841aa720ae0ed1c378bbea368b6330bfe18a36b3 AS base

RUN apt update && DEBIAN_FONTEND=noninteractive apt install -y --no-install-recommends wait-for-it gosu python3 python3-pip && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -U jinja2-cli --break-system-packages

COPY template.conf /config/
COPY 502.html /config/templates/502.html
COPY ./entrypoint.sh /
RUN chmod +x /entrypoint.sh
RUN mkdir -p /etc/nginx/custom && rm -rf /etc/nginx/conf.d/default.conf

ENTRYPOINT ["/bin/bash","/entrypoint.sh"]

# --- app-assets: bundles the baked bench's built frontend assets so the
# app-nginx image serves /assets in image mode. The build context for this
# target is the provisioned frappe-bench tree (see BakeManager.bake), so the
# base-stage COPYs (template.conf/502.html/entrypoint.sh) are staged there too.
# Assets land at /workspace/frappe-bench/assets (bench root, NOT sites/assets:
# the app image keeps real files there and only a symlink at sites/assets, so
# the bake sources this stage from the same place). nginx's configured root
# stays /workspace/frappe-bench/sites (see template.conf `root`); the request
# resolves through that symlink once sites/ is bind-mounted in.
FROM base AS app-assets
COPY assets /workspace/frappe-bench/assets

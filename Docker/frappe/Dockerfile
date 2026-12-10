FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS base

LABEL author=rtCamp
LABEL org.opencontainers.image.source=https://github.com/rtcamp/Frappe-Manager

# The digest is an OCI index (amd64, arm64 and five more), NOT a single-platform manifest -- a
# per-platform digest here would break the arm64 half of bake-images.yml.

# PGDG rather than Debian's own postgresql-client: trixie ships 17 today, and `pg_dump` REFUSES a
# server whose major is newer than its own ("aborting because of server version mismatch" --
# measured live: fm's own bundled postgres is pinned to major 18 in compose.images.yml, and a
# 17 client refused to back it up on first contact with a real daemon). `psql` connects fine in
# that pairing, so the skew shows up only when a backup is taken, which is the worst moment to
# discover it. The client major shipped here is a statement about which servers fm can back up,
# and it has to lead the servers people run, not trail them -- fm's OWN server included; PGDG is
# what keeps that bump a one-line change instead of a wait for the next Debian release.
RUN --mount=type=cache,target=/var/cache/apt/archives,sharing=locked \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache \
    && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y curl ca-certificates gnupg \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor -o /usr/share/keyrings/pgdg.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt $(. /etc/os-release && echo $VERSION_CODENAME)-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
    git \
    mariadb-client \
    postgresql-client-18 \
    gettext-base \
    wget \
    xfonts-75dpi \
    xfonts-base \
    libssl-dev \
    fonts-cantarell \
    libpangocairo-1.0-0 \
    libpango-1.0-0 \
    libharfbuzz0b \
    libpangoft2-1.0-0 \
    media-types \
    pkg-config \
    locales \
    build-essential \
    cron \
    vim \
    sudo \
    iputils-ping \
    watch \
    tree \
    nano \
    less \
    bash-completion \
    libpq-dev \
    libffi-dev \
    liblcms2-dev \
    libldap2-dev \
    libmariadb-dev \
    libsasl2-dev \
    libtiff-dev \
    libwebp-dev \
    redis-tools \
    rlwrap \
    tk8.6-dev \
    ssh-client \
    net-tools \
    make \
    libbz2-dev \
    libsqlite3-dev \
    zlib1g-dev \
    libreadline-dev \
    libncurses-dev \
    python3 \
    xz-utils \
    tk-dev \
    liblzma-dev \
    wait-for-it \
    supervisor \
    psmisc \
    jq \
    gosu \
    fonts-powerline \
    file \
    unzip \
    # Chromium runtime libs for frappe's chrome PDF generator (frappe downloads headless_shell
    # itself, so Debian's own chromium-headless-shell would be a second browser nothing runs)
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libatspi2.0-0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libxkbcommon0 \
    libasound2 \
    && rm -rf /var/lib/apt/lists/*

RUN sed -i -e 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && dpkg-reconfigure --frontend=noninteractive locales

# Group-shared images (see runtime.Dockerfile's /etc/fm-group-shared marker) run as whatever
# host uid supervisor was given, which git's ownership check treats as "dubious" because it
# does not match the tree's build-time owner -- every `bench version`/`bench migrate` git call
# would otherwise refuse to run. System-wide so it applies under every uid, not just frappe's.
RUN git config --system --add safe.directory '*'

ENV WKHTMLTOPDF_VERSION=0.12.6.1-3
RUN ARCH="$(uname -m)" && \
    if [ "$ARCH" = "aarch64" ]; then ARCH=arm64; fi && \
    if [ "$ARCH" = "x86_64" ]; then ARCH=amd64; fi && \
    downloaded_file=wkhtmltox_$WKHTMLTOPDF_VERSION.bookworm_${ARCH}.deb && \
    wget -q https://github.com/wkhtmltopdf/packaging/releases/download/$WKHTMLTOPDF_VERSION/$downloaded_file && \
    case "$ARCH" in \
    amd64) expected=98ba0d157b50d36f23bd0dedf4c0aa28c7b0c50fcdcdc54aa5b6bbba81a3941d ;; \
    arm64) expected=b6606157b27c13e044d0abbe670301f88de4e1782afca4f9c06a5817f3e03a9c ;; \
    *) echo "no pinned checksum for $ARCH" >&2; exit 1 ;; \
    esac && \
    echo "$expected  $downloaded_file" | sha256sum -c - && \
    dpkg -i $downloaded_file && \
    rm $downloaded_file


FROM base AS tooling

ARG FNM_VERSION='1.39.0'
ARG DEFAULT_PYTHON_VERSION='3.14.10'
ARG DEFAULT_NODE_VERSION='24.23.0'
SHELL ["/bin/bash", "-c"]

ENV FNM_VERSION=${FNM_VERSION}
ENV DEFAULT_PYTHON_VERSION=${DEFAULT_PYTHON_VERSION}
ENV DEFAULT_NODE_VERSION=${DEFAULT_NODE_VERSION}
ENV BENCH_USE_UV=true

# setup user
RUN export NAME='frappe' && \
    groupadd -g 1000 $NAME && \
    useradd --no-log-init -r -m -u 1000 -g 1000 -G sudo -s /bin/bash -d /workspace "$NAME" && \
    usermod -a -G tty "$NAME" && \
    echo "$NAME ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers

# for bench wrapper
ENV PATH=/opt/user/.bin:${PATH}

COPY --chmod=0755 ./helper-function.sh /scripts/

RUN mkdir -p /opt/user/conf.d && chown -R frappe:frappe /opt/user

USER frappe

WORKDIR /opt
RUN mkdir -p /workspace && touch /opt/user/.hushlogin

USER root
RUN mkdir -p /etc/bash.bashrc.d
COPY ./bashrc /etc/bash.bashrc.d/fm.bashrc
RUN echo '' >> /etc/bash.bashrc \
    && echo 'if [ -f /etc/bash.bashrc.d/fm.bashrc ]; then' >> /etc/bash.bashrc \
    && echo '    . /etc/bash.bashrc.d/fm.bashrc' >> /etc/bash.bashrc \
    && echo 'fi' >> /etc/bash.bashrc
# Install UV system-wide as root so it's available to all users
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv \
    && mv /root/.local/bin/uvx /usr/local/bin/uvx

# Configure UV to install tools in a shared, non-persistent location
ENV UV_TOOL_DIR=/opt/uv-tools
ENV UV_TOOL_BIN_DIR=/usr/local/bin

# Install fnm (Fast Node Manager) - binary only, Node versions installed later
RUN echo "Installing fnm v${FNM_VERSION}..." && \
    curl -fsSL https://fnm.vercel.app/install | bash -s -- --install-dir /tmp/fnm-install --skip-shell --release "v${FNM_VERSION}" && \
    mv /tmp/fnm-install/fnm /usr/local/bin/fnm && \
    chmod +x /usr/local/bin/fnm && \
    rm -rf /tmp/fnm-install

# ./fmx is copied here, AFTER both downloads: a stray file under it (a local .venv, a test
# artefact) would otherwise invalidate their layers and re-fetch uv and fnm on every build.
COPY --chown=frappe:frappe ./fmx /opt/user/fmx
# --python /usr/bin/python3, never a version: a version the base lacks makes uv download its own
# interpreter into /root, which the bench user cannot enter, and both tools then die "permission
# denied" under supervisor forever.
# fmx is installed from its OWN uv.lock, not from a fresh resolve: `uv tool install` alone would
# pick whatever is newest on the day of the build, so two builds of the same commit could ship
# different rq majors and the version `just test-fmx` exercises would be neither of them.
RUN uv tool install --python /usr/bin/python3 frappe-bench \
    && uv export --frozen --no-dev --no-emit-project --no-hashes \
        --project /opt/user/fmx -o /tmp/fmx-requirements.txt \
    && uv tool install --python /usr/bin/python3 --with-requirements /tmp/fmx-requirements.txt \
        --from /opt/user/fmx fmx \
    && rm -rf /opt/user/fmx /tmp/fmx-requirements.txt \
    && chmod -R 755 /opt/uv-tools

RUN mkdir -p /opt/user/.bin

COPY --chown=frappe:frappe ./supervisord.conf /opt/user/
COPY --chown=frappe:frappe ./frappe-dev.conf /opt/user/
COPY --chown=frappe:frappe --chmod=0755 ./bench-dev-watch.sh /opt/user/
COPY --chown=frappe:frappe --chmod=0755 ./bench-dev-server /opt/user/
COPY --chown=frappe:frappe --chmod=0755 ./bench-wrapper.sh /opt/user/.bin/bench

FROM tooling AS frappe

ENV UV_PYTHON_INSTALL_DIR=/workspace/frappe-bench/.uv/python
ENV UV_CACHE_DIR=/workspace/frappe-bench/.uv/cache

# fnm configuration - CRITICAL: FNM_COREPACK_ENABLED ensures corepack is enabled for ALL Node versions
ENV FNM_DIR=/workspace/frappe-bench/.fnm
ENV FNM_NODE_DIST_MIRROR=https://nodejs.org/dist
ENV FNM_MULTISHELL_PATH=/workspace/frappe-bench/.fnm
ENV FNM_COREPACK_ENABLED=true
ENV PATH="/workspace/frappe-bench/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:${PATH}"

ENV BASH_ENV=/etc/profile.d/fnm.sh
ENV ENV=/etc/profile.d/fnm.sh

# Prebake the pinned Python and Node into /workspace for faster first site creation
USER frappe

RUN mkdir -p /workspace/frappe-bench/.uv/python /workspace/frappe-bench/.fnm /workspace/frappe-bench/.uv/cache && \
    echo "Prebaking Python ${DEFAULT_PYTHON_VERSION}..." && \
    uv python install ${DEFAULT_PYTHON_VERSION} && \
    PYTHON_PATH=$(uv python find ${DEFAULT_PYTHON_VERSION}) && \
    PYTHON_DIR=$(dirname $(dirname $PYTHON_PATH)) && \
    ln -sf python/$(basename $PYTHON_DIR) /workspace/frappe-bench/.uv/python-default && \
    echo "Prebaking Node ${DEFAULT_NODE_VERSION} (corepack auto-enabled via FNM_COREPACK_ENABLED)..." && \
    fnm install ${DEFAULT_NODE_VERSION} && \
    fnm default ${DEFAULT_NODE_VERSION} && \
    echo "Making cache directories writable for any runtime UID..." && \
    chmod -R 777 /workspace/frappe-bench/.uv/cache

ENV COREPACK_HOME=/workspace/frappe-bench/.fnm/corepack

USER root

COPY --chmod=0755 ./entrypoint.sh /
COPY --chmod=0755 ./exec-entrypoint.sh /
COPY --chmod=0755 ./user-script.sh /scripts/
COPY --chmod=0755 ./launch_supervisor_service.sh /scripts/

WORKDIR /workspace



# Setup fnm and python for ALL shell types (login, non-login, interactive, non-interactive)
# Respect existing env vars — only use defaults if not already set
COPY --chmod=755 ./fnm.sh /etc/profile.d/fnm.sh
RUN echo '' >> /etc/bash.bashrc && \
    echo '. /etc/profile.d/fnm.sh' >> /etc/bash.bashrc

ENTRYPOINT ["/bin/bash","/entrypoint.sh"]

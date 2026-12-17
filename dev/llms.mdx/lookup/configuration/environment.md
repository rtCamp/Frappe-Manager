# Environment variables (/lookup/configuration/environment)

fmx also reads a handful of environment variables: some locate fmx itself, others override a config value for one run without editing the file.

<Callout type="info" title="FM_ names are gone, not aliased">
Every variable fmx reads now carries the `FMX_` prefix. An `FM_`-named variable left over from an older setup is silently ignored rather than silently working, so the rename below is spelled out loudly instead of a leftover name quietly doing nothing.
</Callout>

### `FMX_HOME` [#env-fmx-home]

<PropertyMeta defaultValue="`~/frappe`" type="directory path" />

Root directory for all fmx data (benches, services, logs, configs). Must be set before any `fmx` command.

```bash
export FMX_HOME=/srv/frappe
fmx create shop/erp.localhost
```

Everything moves with it; [Workspace layout](/lookup/workspace) shows the tree it produces. Export it from your shell profile to make it stick across sessions.

`FRAPPE_MANAGER_HOME` still works: every published version before this one read that name, and it sits in people's cron entries and CI. `FMX_HOME` wins when both are set.

---

### `FMX_LETSENCRYPT_STAGING` [#env-fmx-letsencrypt-staging]

<PropertyMeta defaultValue="unset (off)" type="`1`, `true` or `yes` enables staging; any other value, including unset, leaves it off" />

Force staging Let's Encrypt server for testing. Prevents hitting production rate limits.

```bash
export FMX_LETSENCRYPT_STAGING=1
fmx ssl add mybench/example.com
```

<Callout type="warn" title="Staging certificates are untrusted">
Staging certificates are issued by "Fake LE Intermediate X1"; browsers will show security warnings. Use only for testing.
</Callout>

**Production rate limits:**

- 50 certificates per registered domain per week
- 5 duplicate certificates per week (same set of names)

**See also:** [Issue an HTTPS certificate: Before you start](/tasks/issue-https-certificate#before-you-start)

---

### `DOCKER_HOST` [#env-docker-host]

<PropertyMeta defaultValue="unset (local daemon)" type="URL (`unix://`, `tcp://`, `ssh://`)" />

fmx shells out to the `docker` CLI for every container and compose operation, so it inherits whichever daemon `DOCKER_HOST` already points `docker` at. That has three concrete effects:

- **Build and switch target the same daemon.** Pointed at a remote host, `fmx bake` builds and loads the image there directly, and a same-host `fmx switch` finds it with no registry involved; see [Move an image to another host](/tasks/move-an-image-to-another-host) for what happens when the image is not already on the target daemon.
- **Forwarded into provisioning.** `fmx create` and `fmx bake` pass `DOCKER_HOST` into the containers that install apps, so a provisioning step that itself calls `docker` reaches the same daemon the outer command does.
- **Agent forwarding refused.** `fmx shell --ssh-agent` refuses when `DOCKER_HOST` starts with `ssh://` or `tcp://`: a forwarded agent socket is a bind mount, and a bind mount resolves on the daemon's own host, never on yours.

---

### CI detection [#env-ci-detection]

fmx treats any of these as a CI runner, one exception aside: an explicit falsey value (`CI=false`, `0`, or empty) does not count, since some tooling sets `CI=false` to say exactly that.

| Variable |
|---|
| `CI` |
| `CONTINUOUS_INTEGRATION` |
| `GITHUB_ACTIONS` |
| `GITLAB_CI` |
| `BUILDKITE` |
| `TEAMCITY_VERSION` |
| `JENKINS_URL` |

Detecting one flips fmx to `--non-interactive` and plain `--progress` automatically, without either flag typed: a step that needs an answer refuses instead of waiting on a terminal that is never going to write one. See [Driving fmx from a script → Running without a human](/lookup/scripting#running-without-a-human) for what that refusal looks like.

---

### Other recognized variables [#env-other]

| Variable | Effect |
|---|---|
| `FMX_THEME` | Output color theme override (`default`, `mono`, `high-contrast`); wins over `[output] theme` |
| `FMX_STYLE` | Output layout override (`none`, `box`, `rail`); wins over `[output] style`. Both the help page and the cards read it, so one setting dresses the whole CLI. On a terminal whose encoding cannot carry `┃`, the glyphs fall back to 7-bit on their own |
| `NO_COLOR` | Disables colored output entirely |
| `GITHUB_TOKEN`, `GIT_TOKEN` | GitHub token for private app repos (`fmx create` / `fmx bake`); either name works, and whichever is set is forwarded into the containers that provision apps |
| `NGROK_AUTHTOKEN` | ngrok auth token for `fmx ngrok` |
| `FMX_DOCKER_IMAGE_TAG` | Override the fmx stack image tag (testing only) |
| `FMX_IMAGE_PREFIX` | Override the repository fmx's own frappe/nginx images come from, default `ghcr.io/rtcamp/frappe-manager` (testing only). Set it with `FMX_DOCKER_IMAGE_TAG` to run against images a fork's CI published, which land under that fork's own owner |
| `DOCKER_DEFAULT_PLATFORM` | Forwarded during `fmx bake`, same as `GIT_TOKEN` above; also set for the duration of a cross-arch bake to steer the provisioning containers, which take no `--platform` of their own, then restored to whatever it was before |
| `UV_LINK_MODE` | Forwarded into the provisioning containers unchanged, same as `GIT_TOKEN` above |
| `SSH_AUTH_SOCK` | Host ssh-agent socket; required for `fmx shell --ssh-agent` on Linux (macOS reaches the host agent through the container runtime instead, and never reads this variable) |
| `DOCKER_CONFIG` | Registry config directory `docker login` wrote to (default `~/.docker`); read to check whether a push or pull target is already authenticated |
| `TMPDIR` | Where `fmx bake` stages its multi-GB build context; unset, bake uses `~/frappe/cache/bake` instead of the system default, since `/tmp` is often a small RAM-backed tmpfs |
| `UV_TOOL_DIR` | Where `fmx self upgrade` looks to recognize a `uv tool install`; only matters with a nonstandard uv tool directory |
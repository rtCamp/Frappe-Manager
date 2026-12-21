# Moving an image to another host (/tasks/move-an-image-to-another-host)

```bash
fmx bake mybench --app-image ghcr.io/acme/mybench:v42 --push
fmx switch mybench ghcr.io/acme/mybench:v42
```

`fmx switch` asks the target daemon whether each image is already there and pulls only what's missing: there's no mode to select, you choose by how you get the image across.

## How to tell it worked [#how-to-tell-it-worked]

`fmx switch` prints a pull step when it fetched something, and nothing when the image was already on the daemon. Either way, a successful switch means both halves of the pair, the app image and its `-nginx` companion, are present and deployed; a missing companion refuses the switch before anything on the bench changes (see [When a pull fails](#when-a-pull-fails)).

## Before you start [#before-you-start]

- You're always moving a **pair**: the app image and its paired `-nginx` assets image (same tag, `-nginx` appended to the repo unless you passed `--nginx-image`). Name both, every time.
- **Same host, same daemon:** nothing to do. `fmx switch` returns immediately once both images are already present; skip `--push`, and a bare `image = "local/mybench"` repo is enough.

The three routes an image can take, all ending at the same place:

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 50}}}%%
flowchart LR
    B["fmx bake"] --> LI[image pair on<br/>the build daemon]
    LI -->|"same host:<br/>no pull"| RD[target daemon]
    LI -->|--push| REG[(registry)] -->|"switch pulls<br/>what is missing"| RD
    LI -->|"docker save<br/>over ssh"| RD
    RD --> RUN[bench containers]
```

## Via a registry [#via-a-registry]

```toml
[build]
push = true                  # or pass --push on the command line
```

`fmx bake --push` publishes both images; `fmx switch` on the target pulls whatever it doesn't already have. The registry host is part of the image ref itself (`image = "ghcr.io/acme/mybench"`), nothing else to configure.

**Authentication is docker's, not fmx's.** A private registry needs one `docker login` on each machine that pushes or pulls, or a login step in CI; `~/.docker/config.json` already stores credentials per registry, including credential helpers (osxkeychain, `pass`, `ecr-login`) fmx has no way to reach. Set `DOCKER_CONFIG` to point fmx (and docker) at a different directory than `~/.docker`.

## Airgapped: save and load [#airgapped-save-and-load]

```bash
docker save ghcr.io/acme/mybench:v42 ghcr.io/acme/mybench-nginx:v42 \
  | ssh prod docker load
ssh prod "fmx switch mybench ghcr.io/acme/mybench:v42"
```

The presence check is what makes this work: the images are already on the target daemon, so the switch uses them and never contacts a registry. Skip the transport and the pull that follows is what fails, naming the image it couldn't get.

## Digest references [#digest-references]

`fmx switch` accepts a digest (`name@sha256:...`) exactly like a tag; the presence check resolves either shape against the target daemon, so the no-pull-when-already-there rule covers digests too. A digest is the stricter choice for production: a tag can be moved to point at a different image under a bench already running it, a digest cannot.

<Callout type="warn" title="docker save/load drops registry provenance">
An image shipped by `docker save`/`docker load` satisfies the tag it was saved under but never a digest reference. If an airgapped target needs a specific digest, push to a registry reachable from both ends instead.
</Callout>

## Platforms (CPU architectures) [#platforms-cpu-architectures]

A bake has to target the architecture the image will **run** on, not necessarily the one it builds on. When the build host and the run host differ, set the target explicitly:

```bash
fmx bake --platform linux/amd64 ...   # or [build].platform in config
```

Nothing detects the target for you. Cross-arch bakes need emulation (Rosetta or binfmt; Docker Desktop ships it) and only work with the default `[build].source = "provision"`: a `workspace` snapshot contains host-arch binaries, so fmx refuses it for a cross-arch build, because the daemon can only load a single-platform image and would load the wrong one.

A comma-separated platform value is refused outright; push a multi-architecture manifest list yourself from a container-driver buildx builder if you need one.

## When a pull fails [#when-a-pull-fails]

fmx names which of two things is wrong rather than passing through the raw registry error:

```
Could not pull ghcr.io/acme/mybench:v42: no docker login for ghcr.io was found. If that
image is private, run `docker login ghcr.io` here and retry: fmx uses the daemon's own
credentials and holds none itself. The registry said: manifest unknown
```

That matters because registries disagree about how they refuse an anonymous request for a private image: Docker Hub says `pull access denied`, GHCR says `manifest unknown`, indistinguishable from an image that was never pushed. When you ARE logged in, the same failure instead points at the image and at `fmx bake --push`.

Other diagnosed causes, each with its own named remedy instead of the raw error: a broken credential helper (blocks every pull, public images included), rate limiting, a DNS or proxy failure, an intercepting proxy's untrusted TLS certificate, and a full disk.

A **half-published pair** (the app image pushed, its nginx companion didn't) is caught at fetch time: the app image's `fm.nginx.image` label names a companion fmx then can't find, so it refuses before touching the running bench. Push the companion by hand, or re-run `fmx bake --push` to retry both.

## Go deeper [#go-deeper]

<Cards>
<Card title="Building an image" href="/tasks/build-an-image">
Produce the pair this page moves.
</Card>

<Card title="Deploying an image" href="/tasks/deploy-an-image">
What happens once the image is on the target daemon.
</Card>

<Card title="Running fmx in CI" href="/tasks/deploy-from-ci">
Bake on a runner, push, and switch over SSH.
</Card>
</Cards>
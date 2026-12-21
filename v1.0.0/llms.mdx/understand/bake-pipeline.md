# How a bake works (/understand/bake-pipeline)

**Baking** is a separate act from deploying: `fmx bake` only ever produces images, on this host's Docker daemon, and never touches a running bench. Nothing a bake does is live until something later chooses to run it.

## One bake, two images [#one-bake-two-images]

A bake builds an image **pair**: an app image carrying the code, the virtualenv and the built assets, and a matching nginx companion serving those same built assets statically. They're named together by a label precisely so they can never drift apart later: a deploy moves them together, and pruning keeps or removes them together, rather than treating the nginx half as an independent artifact someone could leave behind on an old release.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}}}%%
flowchart TB
    START(["fmx bake"]) --> MODE{apps from?}
    MODE -->|bench named| APPS["its cloned repos<br/>or --source workspace"]
    MODE -->|standalone| APPS2["--apps / --config"]
    APPS --> PROV[provision a temp tree]
    APPS2 --> PROV
    PROV --> APPIMG["buildx: app image"]
    APPIMG --> NGINX["buildx: nginx companion"]
    NGINX --> PUSH{--push?}
    PUSH -->|no| DONE(["pair on this daemon"])
    PUSH -->|yes| DONE2(["pair pushed"])
```

## Where the code actually comes from [#where-the-code-actually-comes-from]

The default source for a bench-mode bake is not your workspace: for each app, it reads the cloned repo's own origin and branch and clones that fresh into the build, the same clone a brand new bench would do. That default exists so a bake is reproducible from source control rather than from whatever happens to be sitting on this one disk, uncommitted changes and unpushed commits included.

Baking the workspace exactly as it stands, uncommitted changes and all, is a different, explicit choice: a snapshot of the bench's on-disk code, virtualenv and built assets as they are right now, rather than a clone of anything. The two are genuinely different artifacts, not two ways of asking for the same image, which is why picking the wrong one can silently ship code that looks right locally and isn't what the build actually contains.

## Why an image bench can't be baked from [#why-an-image-bench-cant-be-baked-from]

Baking needs an editable workspace to read code out of. An image-runtime bench has none: its apps already live inside the image it runs, not on the host. Building a new release from an image bench's own state means baking standalone or from a mount bench instead, the same way [a bench's runtime can't be changed after create](/understand/runtimes#runtime-is-fixed-at-create-time) in general.

## Why baking from one bench deploys to a different one [#why-baking-from-one-bench-deploys-to-a-different-one]

A mount bench can bake its own code into an image, but it can never switch itself onto that image: runtime is fixed at create time, and a mount bench stays mount. The image it produces is for a *separate*, image-runtime bench, created once and then moved forward by later bakes and switches. A mount bench baking its own releases is normal: it's the development bench that produces what a production bench runs, not a production bench in waiting.

## See also [#see-also]

<Cards>
<Card title="How a switch works" href="/understand/deploy-pipeline">
What deploys the image pair this page produces.
</Card>

<Card title="Build an image" href="/tasks/build-an-image">
The commands: standalone vs bench-mode bakes, flags, every way a bake can end.
</Card>
</Cards>
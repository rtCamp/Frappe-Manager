# Runtimes: mount vs image (/understand/runtimes)

Runtime decides where a bench's code lives, and it is locked in when the bench is created. There is no command that moves a bench between the two afterwards.

| | `mount` (default) | `image` |
|---|---|---|
| Code lives in | an editable **workspace** on your disk, bind-mounted into the containers | an immutable **Docker image**, baked ahead of time |
| Change code by | editing files (changes are live) | building a new image and switching to it |
| Made for | development, simple servers | production: repeatable deploys, instant rollbacks |

## Mount: the editable workspace [#mount-the-editable-workspace]

A mount bench's apps live in a normal bench directory you can edit, commit from, and debug against directly, rather than inside a container layer. Everything code-related works against that workspace: grafting an app onto the bench, swapping the Python or Node toolchain, provisioning the current state into an image. A workspace can also be seeded from an already-baked image instead of built from scratch, which is near-instant compared to cloning and installing apps one at a time.

## Image: the immutable release [#image-the-immutable-release]

An image bench is *born* on a release, not permanently pinned to it: fmx keeps only the repository name in the bench's own config, while the exact tag it's currently running is tracked separately and rewritten on every deploy.

Baking produces two images, not one: the app image holds the code, the virtualenv and the built assets, and a paired nginx image holds those same built assets again for the bench's own nginx to serve from.

The rule underneath both is simple: **state on the host survives a deploy, state in the image or container layer does not.** In practice an image bench keeps only mutable data host-side, the site directory, logs and config, never the apps or the built assets, and never the database: the database stays on whichever server the bench uses regardless of runtime.

There is nothing to edit on an image bench, and that is the point:

- deploys are atomic and repeatable, and rolling back is pointing the same pipeline at an older image instead of a new one; see [How a switch works](/understand/deploy-pipeline).
- settings can still change after create (environment, upload limit, restart policy, redis endpoints), but code and toolchain cannot: those are baked in, so a request to change them is refused rather than silently ignored.
- alias domains, admin tools and app code changes are separate operations now, and the last of those still needs an editable workspace, so it is refused on an image bench the same way.

## Do you have to bake for production [#do-you-have-to-bake-for-production]

No. A mount bench under `-e prod` is a production bench: Gunicorn, restart on crash, no admin tools. Stock frappe and erpnext need no image to serve a public domain.

Baking buys what happens after the *first* deploy. Every release is an image, so a deploy is `fmx switch` to a new tag and an undo is `fmx switch --previous`, each one command. A mount bench has no releases to move between, so `fmx switch` refuses it outright and a bad deploy is undone by hand, against the only copy of the code that exists.

That is the whole trade: an image bench costs a build step per release and gives up editing on the server; a mount bench starts faster and leaves you no way back.

## Runtime is fixed at create time [#runtime-is-fixed-at-create-time]

There is no command that flips a bench from one runtime to the other, in either direction. Needing the opposite of what a bench already is always means creating a *new* bench, not converting the existing one:

- an editable copy of what an image bench runs comes from seeding a new workspace bench from the same image, leaving the image bench untouched.
- an image bench comes from creating one directly on a pre-built image, then moving it forward with later bakes and switches.

This is a deliberate asymmetry, not a missing feature: the two runtimes keep different things durable (a workspace keeps edits, an image keeps reproducibility), and a conversion command would have to decide which guarantee to break.

## Three image flags, three jobs [#three-image-flags-three-jobs]

Three flags all name image references at create or bake time, which is exactly why they get confused: one names the image a bench's containers actually run, and is what later deploys move forward; one only fills a fresh workspace once, from a baked image's apps, and is never read again after create; one says what the runtime Dockerfile builds from when baking a new image. They answer three different questions, what runs now, what do I start editing from, what do I build on top of, and only the first of them is a persistent, moving pin. See the [`fmx create`](/lookup/commands/create) and [`fmx bake`](/lookup/commands/bake) references for exactly which command takes which flag.

## Runtime and environment combine freely [#runtime-and-environment-combine-freely]

Runtime says where code lives; [environment](/understand/environments) says how the web process runs. All four combinations are valid.

The one asymmetry: developer mode is refused on an image bench even in a `dev` environment, because DocType authoring writes app source files into the container layer that the next deploy throws away. An image bench that wants developer mode needs to be a mount bench instead.

## Where to next [#where-to-next]

<Cards>
<Card title="Create your first bench" href="/start/first-bench">
The hands-on walkthrough: cloning, installing apps, and seeing a site serve.
</Card>

<Card title="How a switch works" href="/understand/deploy-pipeline">
What baking and switching actually do to an image bench.
</Card>
</Cards>
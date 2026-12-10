# Your first bench (/start/first-bench)

By the end of this page, a Frappe site is running at a `.localhost` address in your browser, and you are logged in as Administrator. This assumes [fmx is installed](/start/install-fmx).

<Steps>
<Step>
## Create the bench [#1-create-the-bench]

```bash
fmx create shop/erp.localhost --apps erpnext
```

`shop` is the bench name, `erp.localhost` is the site it serves, and `--apps` names what to install on it. Creating a bench also starts it. You never name Frappe itself; it is always installed first.

Success looks like fmx printing a URL, an administrator login and the installed apps when it finishes. The first `fmx create` on a machine also pulls the shared Docker images and starts the shared database and proxy every bench uses, so it takes a few minutes; later creates are fast.
</Step>

<Step>
## Open the site [#2-open-the-site]

Visit `http://erp.localhost` and log in as `Administrator`. Read the password back any time with:

```bash
fmx info shop
```

Success looks like the Frappe desk loading once you paste that password in.
</Step>
</Steps>

If creation fails partway through, fmx leaves the half-built bench in place rather than guessing what to do with it: [Bench creation failed partway through](/troubleshoot#bench-creation-failed-partway-through) covers the cleanup.

## Next [#next]

This created a **dev** bench; [Environments](/understand/environments) covers the other choice, prod, and why it matters once this bench leaves your machine. Adding ERPNext or another app: [Installing an app](/tasks/installing-an-app). The commands you will reach for daily (`list`, `info`, `stop`, `logs`, `shell`, `delete`) are in the [command reference](/lookup).
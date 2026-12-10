# Quick answers (/lookup/faq)

Something actually broken? See [Troubleshooting](/troubleshoot) instead. These are quick answers that cross more than one page.

| Question | Answer |
|---|---|
| How do I update fmx itself? | `fmx self upgrade`, then `fmx services migrate`, then `fmx migrate all`, in that order. See [Migrations](/lookup/migrations#the-two-tiers) for why the order matters. |
| How do I remove fmx completely from a host? | `fmx self uninstall`. Prints the full plan (every bench, the shared services, pulled/built images, the dev CA in trust stores, each with a size) before touching anything; `--dry-run` shows the plan without asking, `-y`/`--yes` skips the confirmation, `--only` narrows the run to `benches`, `services`, `host`, or `trust`. fmx's own package stays installed. See [`fmx self`](/lookup/commands/self). |
| Why does `fm` print a deprecation warning? | `fm` and `fmx` run the same program, but `fm` prints one line on stderr every run and will be withdrawn in a later release. Switch scripts and cron jobs to `fmx`. |
| How do I use a private GitHub repo for an app? | Pass `--github-token YOUR_TOKEN`, or export `GITHUB_TOKEN` first; works on `fmx create` and `fmx apps add`. fmx never writes the token to disk. See [Installing an app](/tasks/installing-an-app). |
| How do I change the Administrator password? | `bench set-admin-password` inside the bench container, without losing data. `fmx reset --admin-pass` also sets it, but reinstalls the site from scratch and destroys everything in it. |
| How do I reset a bench to a clean state? | `fmx reset mybench` drops the site's database and reinstalls every app; all site data is lost. Refused on a bench with its own `[database]` entry, since that schema isn't fmx's to drop. See [`fmx reset`](/lookup/commands/reset). |
| How do I back up my bench? | `fmx shell mybench -c "bench backup --with-files"`. Backups are Frappe's job; fmx just runs the command. See [Back up and restore site data](/tasks/back-up-and-restore-site-data). |
| How do I run bench commands like migrate or build? | `fmx shell mybench -c "bench migrate"`, or `fmx shell mybench -- bench build`, or drop into an interactive shell first with a bare `fmx shell mybench`. `fmx shell mybench --bench-console` opens a Frappe console with `frappe` already initialised. fmx never wraps `bench` subcommands. |
| How do I share my bench for testing? | `fmx ngrok mybench --auth-token YOUR_TOKEN` for a temporary public URL (sign up at ngrok.com for a token). See [Expose a local bench temporarily](/tasks/expose-a-local-bench-temporarily) for saving the token and for a stable custom domain instead. |

**See also:** [Troubleshooting](/troubleshoot), [Migrations](/lookup/migrations), [Commands](/lookup/commands)
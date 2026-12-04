# Getting started

Two pages from nothing to a running Frappe bench on your machine. Install fmx, then create a bench: the prerequisites are Docker, Python 3.13 or 3.14, Git, and ports 80 and 443 free, and the [full checklist](installation.md#before-you-install) is the first thing on the installation page.

<div class="grid cards" markdown>

-   :lucide-package:{ .lg .middle } &nbsp; **[Installation](installation.md)**

    ---

    The installer script, or uv, pipx and pip, with the development branch inside each. Also Windows under WSL 2, where fmx keeps its files, and the three-command upgrade.

-   :lucide-play:{ .lg .middle } &nbsp; **[Your first bench](quick-start.md)**

    ---

    `fmx create mybench`, opening the site, the administrator password, what to do when a create fails halfway, and the handful of commands you will use every day.

</div>

After that, read [How fmx works](../concepts/index.md): five minutes on the two choices, runtime and environment, that every later decision depends on. [On your machine](../develop/index.md) covers the daily loop, [Running a server](../server/index.md) covers hosting one, and [Deployment](../deploy/index.md) covers shipping a bench to it.

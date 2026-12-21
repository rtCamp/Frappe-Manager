# Deploying your first bench to a server (/start/deploy-to-a-server)

By the end of this page, one domain you own answers over HTTPS, served by a bench on a server you control. You verify it with one `curl`: DNS, the certificate and the bench all in place together.

You need a fresh Ubuntu server you can reach over SSH as `root`, and a domain whose DNS you can point at it. Nothing has to be installed on it first. Throughout, replace `shop.example.com` with that domain and `clientone` with whatever you want the bench called.

<Steps>
<Step>
## Point DNS at the server [#1-point-dns-at-the-server]

Create an `A` record (or `AAAA`) for `shop.example.com` pointing at the server's IP, and open ports 80 and 443 in your firewall or cloud security group. fmx's proxy binds both, and the certificate in step 3 is issued by a challenge that must reach port 80 from the internet.

Nothing else on the server is a prerequisite: the installer in the next step brings its own.
</Step>

<Step>
## Install fmx [#2-install-fmx]

SSH in as `root` and run the installer, naming your own GitHub username:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | \
  bash -s -- --with-docker --ssh-key-from-github YOUR-GITHUB-USER
```

As root on a fresh server this creates a `frappe` user to own the benches, puts it in the `docker` group, installs Docker Engine and Compose (`--with-docker`), installs `uv` and `fmx` for that user, and sets up its `PATH` and shell completion. `--ssh-key-from-github` fetches your public keys from `https://github.com/YOUR-GITHUB-USER.keys` and appends them to `frappe`'s `authorized_keys`; the account has no password, so those keys are the only way in, and a failed or empty fetch refuses the whole install rather than leaving you locked out. The script first prints its plan for `frappe`'s own state (not root's) and asks `Proceed? [Y/n]:` on your terminal; an SSH session as root has one, so you answer there even though the script arrives through a pipe. Provisioning with no terminal at all (cloud-init, CI) adds `--yes`. [The install script](/lookup/installer) has every option.

Then SSH in directly as that user and check it answers:

```bash
ssh frappe@<host>
fmx --version
```

fmx refuses to run as root, so every command from here on runs as `frappe` and none of them uses `sudo` (the user is not in that group; `usermod -aG sudo frappe` adds it if you want one later).

Not a fresh server? [Installing fmx](/start/install-fmx) covers a machine that already has a user, Docker, or `uv`.
</Step>

<Step>
## Create the production bench [#3-create-the-production-bench]

A bake builds your apps into an image; the bench then runs that image rather than code on disk. Build it, then create the bench on it:

```bash
fmx bake --apps frappe --apps erpnext:version-16 --app-image local/clientone:v1
fmx create clientone/shop.example.com -e prod --runtime image \
  --app-image local/clientone:v1
```

Success looks like the usual `fmx create` output: a URL, a login and the installed apps.

The bench is `clientone` and the site it serves is `shop.example.com`. A bench name is a name, not a domain, and naming both halves is what gives a bench a first site named differently from itself.
</Step>

<Step>
## Add HTTPS [#4-add-https]

Validate first, then issue the real certificate. The address names both halves, the bench and the site on it:

```bash
fmx ssl add clientone/shop.example.com --test-ca
fmx ssl add clientone/shop.example.com
```

Success is `Certificate generated successfully` from the second command. Staging has no rate limit, so rehearsing there first costs nothing, and the rehearsal keeps nothing: `--test-ca` installs no certificate and writes no redirect. See [Issuing a certificate](/tasks/issue-https-certificate#before-you-start) for what each command checks.

Issuing the real one also writes the HTTP-to-HTTPS redirect, so `http://shop.example.com` stops serving over plain HTTP from here on.

fmx installs no renewal timer on its own: see [Keeping certificates renewed](/tasks/keep-certificates-renewed#renewals) to automate it before this certificate expires.
</Step>

<Step>
## Verify [#5-verify]

```bash
fmx info clientone
curl -I https://shop.example.com
```

Success looks like `HTTP/2 200` (or `HTTP/1.1 200`) from `curl`. That status means DNS, the proxy, the certificate and the bench are all in place.
</Step>
</Steps>

## Next [#next]

A second domain on this same server repeats steps 3 to 5 (a new bench, or `fmx create clientone/second.example.com` on this one) with its own `fmx create` and `fmx ssl add`; domains must be unique across the host, see [Pointing a domain at a bench](/tasks/point-a-domain-at-a-bench). Before leaving this server unattended for long: [Backing up and restoring site data](/tasks/back-up-and-restore-site-data) and [monitoring with New Relic](/tasks/monitor-with-new-relic).
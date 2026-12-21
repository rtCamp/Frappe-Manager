"""
acme.sh-based SSL certificate service implementation.

Provides certificate issuance, renewal, and management using acme.sh client,
following dependency injection pattern for testability and maintainability.
"""

import os
import shutil
import subprocess
from pathlib import Path

from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.ssl_manager.certificate import SSLCertificate
from frappe_manager.ssl_manager.certificate_exceptions import (
    SSLCertificateGenerateFailed,
    SSLCertificateNotFoundError,
)
from frappe_manager.utils.config_keys import declared_field
from frappe_manager.utils.subprocess import stream_command_output

LETSENCRYPT_PRODUCTION_SERVER = "https://acme-v02.api.letsencrypt.org/directory"
LETSENCRYPT_STAGING_SERVER = "https://acme-staging-v02.api.letsencrypt.org/directory"

# `curl | sh` plus acme.sh's own bootstrap hangs completely if get.acme.sh's host is
# unreachable, with no sign fm has even started. 5 minutes is ample for a slow network and
# still fails fast enough that `fmx create`/`fmx ssl add` do not hang forever on a dead mirror.
ACMESH_INSTALL_TIMEOUT_SECONDS = 300
# Both --issue and --renew legitimately run for MINUTES: acme.sh's own DNS-01 propagation wait
# (a live DNS lookup against the authoritative nameserver, which can lag well behind the API
# write) is the dominant cost here, not a bug to kill early. 15 minutes is well past any
# observed propagation delay while still catching a daemon or network that will never answer.
ACMESH_ISSUE_TIMEOUT_SECONDS = 900
# `--remove` only deregisters with the CA and renames the local config -- no DNS propagation
# wait -- so it gets a much shorter bound than issuance/renewal.
ACMESH_REMOVE_TIMEOUT_SECONDS = 120


class AcmeShCertificateService:
    """
    SSL certificate service using acme.sh client.

    Supports:
    - HTTP-01 challenge (webroot validation)
    - DNS-01 challenge (Cloudflare API)
    - CNAME delegation for custom domains

    Follows dependency injection pattern with OutputHandler for display operations.
    """

    _acmesh_installed = False

    def __init__(
        self,
        ssl_service_dir: Path,
        webroot_dir: Path,
        acmesh_home: Path | None = None,
        output_handler: OutputHandler | None = None,
        bench_config=None,
    ):
        self.logger = get_logger(component="acmesh")
        self.webroot_dir = webroot_dir
        self.root_dir = ssl_service_dir / "acmesh"
        self.acmesh_home = acmesh_home or (ssl_service_dir / "acmesh" / ".acme.sh")
        self.acmesh_bin = self.acmesh_home / "acme.sh"
        self.output = output_handler or get_global_output_handler()
        # Carried solely so get_dns_credentials_for_certificate can reach the bench tier,
        # `[ssl.dns_providers]`. Without it that tier is unreachable at issuance and
        # renewal, which made `fm ssl dns-config cloudflare <bench>` a write-only command: the
        # credential landed on disk, `--show` displayed it, and nothing could ever use it. None for
        # standalone (`fm ssl add --standalone`) certificates, which have no bench.
        self.bench_config = bench_config

        self.root_dir.mkdir(parents=True, exist_ok=True)

        self._ensure_acmesh_installed()

    def _ensure_acmesh_installed(self):
        """
        Install acme.sh if not present.

        Uses class-level caching to avoid repeated installation checks.
        """
        if AcmeShCertificateService._acmesh_installed and self.acmesh_bin.exists():
            return

        if self.acmesh_bin.exists():
            self.output.debug(f"acme.sh found at {self.acmesh_bin}")
            AcmeShCertificateService._acmesh_installed = True
            return

        self.output.change_head("Installing acme.sh", limit=f"{ACMESH_INSTALL_TIMEOUT_SECONDS}s")
        try:
            # noreply@acme.sh: Let's Encrypt discontinued renewal-notification emails (June 2025),
            # so there is no real address to lose.
            # --nocron: acme.sh's default install adds a daily crontab entry that renews
            # certificates OUTSIDE fm -- the renewed files sit in acme's home while the
            # copies fm linked into nginx-proxy stay stale, and nginx never reloads.
            # Renewal is fm's job (fm ssl renew), so the cron must never exist.
            # --noprofile: nor may the installer patch the user's shell profile with its
            # acme.sh.env line; fm always invokes the binary by absolute path.
            # (get.acme.sh forwards every arg after email= to `acme.sh --install-online`.)
            install_cmd = (
                f"curl -s https://get.acme.sh | sh -s email=noreply@acme.sh"
                f" --nocron --noprofile --home {self.acmesh_home}"
            )
            result = subprocess.run(
                install_cmd, shell=True, check=True, capture_output=True, text=True, timeout=ACMESH_INSTALL_TIMEOUT_SECONDS
            )

            account_conf = self.acmesh_home / "account.conf"
            if account_conf.exists():
                content = account_conf.read_text()
                content = content.replace("#LOG_FILE=", "LOG_FILE=")
                content = content.replace("#LOG_LEVEL=", "LOG_LEVEL=")
                account_conf.write_text(content)
                self.output.info(f"Enabled logging in {account_conf}")

            self.output.effect("acme.sh installed")
            AcmeShCertificateService._acmesh_installed = True
        except subprocess.CalledProcessError as e:
            error_msg = f"Failed to install acme.sh: {e.stderr}"
            self.output.display_error(error_msg)
            raise Exception(error_msg)
        except subprocess.TimeoutExpired:
            error_msg = (
                f"acme.sh install did not finish within {ACMESH_INSTALL_TIMEOUT_SECONDS}s "
                "(get.acme.sh may be unreachable); nothing was installed."
            )
            self.output.display_error(error_msg)
            raise Exception(error_msg)

    def _run_acmesh_command(
        self, args: list, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess:
        """
        Run acme.sh command with proper environment.

        Args:
            args: Command arguments (without acme.sh binary path)
            env: Additional environment variables
            timeout: Seconds before an unfinished invocation is killed; None (default) leaves
                it unbounded. A timeout is reported as a failed CompletedProcess, never raised,
                since every caller reads `result.returncode`/`result.stderr`.

        Returns:
            CompletedProcess result
        """
        cmd = [str(self.acmesh_bin)] + args
        self.output.info(f"Running acme.sh: {' '.join(args)}")

        command_env = os.environ.copy()
        command_env["LE_WORKING_DIR"] = str(self.acmesh_home)

        if env:
            command_env.update(env)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, env=command_env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                cmd, returncode=-1, stdout="", stderr=f"acme.sh timed out after {timeout}s"
            )

        if result.returncode != 0:
            self.output.debug(f"acme.sh failed: {result.stderr}")
            if result.stdout:
                self.output.debug(f"acme.sh stdout: {result.stdout}")
        else:
            self.output.debug("acme.sh succeeded")
            if result.stdout:
                self.output.debug(f"acme.sh output: {result.stdout}")

        return result

    def _clear_cached_dns_credentials(self):
        """
        Clear cached DNS credentials from acme.sh account.conf.

        When users update their Cloudflare API credentials in FM config, acme.sh may
        continue using old cached credentials from account.conf, causing authentication
        failures. This method removes cached DNS provider credentials while preserving
        all other acme.sh settings (ACME account configuration, CA preferences, etc.).

        Credentials cleared:
        - SAVED_CF_Token: Cloudflare API Token
        - SAVED_CF_Account_ID: Cloudflare Account ID
        - SAVED_CF_Key: Cloudflare Global API Key (legacy)
        - SAVED_CF_Email: Email for Global API Key auth
        - SAVED_CF_Zone_ID: Zone ID (optional optimization)

        This ensures acme.sh always uses fresh credentials from FM configuration
        instead of potentially stale/revoked cached values.

        Note: This does NOT affect the ACME account key stored in ca/ directory,
        which is required for certificate management and renewals.
        """
        account_conf = self.acmesh_home / "account.conf"
        if not account_conf.exists():
            self.output.debug("account.conf not found, skipping credential cache clear")
            return

        try:
            content = account_conf.read_text()
            lines = content.split("\n")

            # acme.sh stores mutable account config with a SAVED_ prefix; that's what gets stripped here.
            stale_cred_prefixes = (
                "SAVED_CF_Token=",
                "SAVED_CF_Account_ID=",
                "SAVED_CF_Key=",
                "SAVED_CF_Email=",
                "SAVED_CF_Zone_ID=",
            )

            original_count = len(lines)
            filtered_lines = [line for line in lines if not line.startswith(stale_cred_prefixes)]
            removed_count = original_count - len(filtered_lines)

            account_conf.write_text("\n".join(filtered_lines))

            if removed_count > 0:
                self.output.info(f"Cleared {removed_count} cached DNS credential line(s) from account.conf")
            else:
                self.output.debug("No cached DNS credentials found in account.conf")

        except Exception as e:
            # Non-fatal: log warning but don't block certificate operations
            # Environment variables will still override cache if present
            self.output.warning(f"Failed to clear cached credentials: {e}")

    def _stream_acmesh_command(
        self,
        args: list,
        env: dict[str, str] | None = None,
        show_live_output: bool = True,
        timeout: float | None = None,
    ) -> int:
        """
        Run acme.sh command with live output streaming from stdout/stderr.

        Streams stdout/stderr in real-time via a rolling window (last 5 lines) while the
        command runs, since certificate generation and DNS propagation can take minutes with
        no other feedback. acme.sh outputs debug info to stderr when --debug is used.

        `timeout`, when set, bounds the WHOLE invocation including any DNS-propagation wait
        acme.sh performs internally -- the caller must size it to outlast that wait, not to a
        typical network round trip.
        """
        cmd = [str(self.acmesh_bin)] + args
        self.output.info(f"Running acme.sh with streaming: {' '.join(args)}")

        command_env = os.environ.copy()
        command_env["LE_WORKING_DIR"] = str(self.acmesh_home)
        if env:
            command_env.update(env)

        if show_live_output:
            exit_code_holder = [0]

            def stream_with_exit_tracking():
                for source, line in stream_command_output(cmd, env=command_env, cwd=None, timeout=timeout):
                    if source == "exit_code":
                        exit_code_holder[0] = int(line.decode())
                    yield source, line

            self.output.live_lines(stream_with_exit_tracking(), padding=(0, 0, 0, 2), lines=5)
            return exit_code_holder[0]
        exit_code = 0
        for source, line in stream_command_output(cmd, env=command_env, cwd=None, timeout=timeout):
            if source == "exit_code":
                exit_code = int(line.decode())
        return exit_code

    def generate_certificate(self, certificate: SSLCertificate, test_ca: bool = False) -> tuple[Path, Path]:
        """
        Issue individual certificate using acme.sh.

        Each certificate is issued for a single domain only (no SANs).

        Args:
            certificate: Certificate configuration
            test_ca: If True, skips copying cert files to permanent location (staging only)

        Returns:
            Tuple of (privkey_path, fullchain_path)

        Raises:
            SSLCertificateGenerateFailed: If certificate generation fails
            SSLCertificateNotFoundError: If generated certificate files not found
        """
        self.output.change_head(f"Generating SSL certificate for {certificate.domain}")

        use_staging = os.getenv("FMX_LETSENCRYPT_STAGING", "").lower() in ("1", "true", "yes")
        if use_staging:
            self.output.print(
                "[fm.warn]Using Let's Encrypt STAGING server (test certificates)[/fm.warn]",
                emoji_code=":warning:",
            )

        ca_server = LETSENCRYPT_STAGING_SERVER if use_staging else LETSENCRYPT_PRODUCTION_SERVER
        # Staging gets a warning above; production -- the common case -- was named nowhere, so
        # "which CA actually signed this certificate?" had no answer on any surface.
        self.output.info(f"CA: {ca_server}")

        args = [
            "--home",
            str(self.acmesh_home),
            "--issue",
            "-d",
            certificate.domain,
            "--server",
            ca_server,
            "--force",
            "--debug",
            "2",
        ]

        env = {}

        if certificate.challenge_type.value == "http01":
            self.output.debug(f"Using HTTP-01 challenge with webroot: {self.webroot_dir}")
            args.extend(["-w", str(self.webroot_dir)])

        elif certificate.challenge_type.value == "dns01":
            self.output.debug("Using DNS-01 challenge with Cloudflare")

            self._clear_cached_dns_credentials()

            from frappe_manager.ssl_manager.ssl_utils import get_dns_credentials_for_certificate

            try:
                dns_creds = get_dns_credentials_for_certificate(certificate, self.bench_config)
                if dns_creds:
                    env.update(dns_creds)
            except Exception as e:
                self.output.display_error(
                    f"Failed to get DNS credentials for {certificate.domain}: {e}. No certificate was issued."
                )
                raise

            delegation_cname = declared_field(certificate, "delegation_cname")
            if delegation_cname:
                self.output.debug(f"Using challenge alias: {delegation_cname}")
                args.extend(["--dns", "dns_cf", "--challenge-alias", delegation_cname])
            else:
                args.extend(["--dns", "dns_cf"])

        exit_code = self._stream_acmesh_command(
            args, env=env, show_live_output=True, timeout=ACMESH_ISSUE_TIMEOUT_SECONDS
        )

        if exit_code != 0:
            self.output.display_error(
                f"Certificate generation failed for {certificate.domain}; no certificate was "
                "issued. See the acme.sh output above for the cause."
            )
            raise SSLCertificateGenerateFailed(certificate.domain)

        cert_dir = self.acmesh_home / certificate.domain
        if not cert_dir.exists():
            cert_dir_ecc = self.acmesh_home / f"{certificate.domain}_ecc"
            if cert_dir_ecc.exists():
                cert_dir = cert_dir_ecc

        key_path = cert_dir / f"{certificate.domain}.key"
        fullchain_path = cert_dir / "fullchain.cer"

        if not fullchain_path.exists() or not key_path.exists():
            self.output.display_error(
                f"acme.sh reported success for {certificate.domain} but left no certificate files "
                f"in {cert_dir}; nothing was issued or linked, so retrying is safe."
            )
            raise SSLCertificateNotFoundError(certificate.domain)

        if test_ca:
            self.output.effect(f"Certificate generated (staging) for {certificate.domain}", changed=False)
            self.output.effect(
                "[fm.warn]Skipped: Copying certificate files (test-CA rehearsal)[/fm.warn]",
                emoji_code=":fast_forward:",
                changed=False,
            )
            return (key_path, fullchain_path)

        dest_dir = self.root_dir / certificate.domain
        dest_dir.mkdir(parents=True, exist_ok=True)

        dest_key = dest_dir / "key.pem"
        dest_fullchain = dest_dir / "fullchain.pem"

        self.output.info(f"Copying certificates to {dest_dir}")
        shutil.copy(fullchain_path, dest_fullchain)
        shutil.copy(key_path, dest_key)

        self.output.info(f"Certificate generated successfully for {certificate.domain}")
        return (dest_key, dest_fullchain)

    def renew_certificate(self, certificate: SSLCertificate, test_ca: bool = False) -> bool:
        """
        Renew certificate using acme.sh.

        Args:
            certificate: Certificate to renew
            test_ca: If True, skips copying cert files to permanent location (staging only)

        Returns:
            True if renewal succeeded, False otherwise
        """
        self.output.change_head(f"Renewing SSL certificate for {certificate.domain}")

        env: dict[str, str] = {}

        if certificate.challenge_type.value == "dns01":
            # The clear below wipes acme.sh's own SAVED_CF_* values, which for a --renew are the
            # only credential it would otherwise have: unlike generate_certificate, renew passes no
            # -d --dns flags and relies on the per-domain conf acme.sh already stored. Clearing
            # without re-supplying left the dns_cf plugin with nothing to authenticate with, so
            # every DNS-01 renewal failed and SSLCertificateManager silently re-issued instead
            # ("Certificate not found in acme.sh"), burning Let's Encrypt duplicate-certificate
            # allowance on what should have been a renewal.
            self._clear_cached_dns_credentials()

            from frappe_manager.ssl_manager.ssl_utils import get_dns_credentials_for_certificate

            try:
                dns_creds = get_dns_credentials_for_certificate(certificate, self.bench_config)
                if dns_creds:
                    env.update(dns_creds)
            except Exception as e:
                self.output.display_error(
                    f"Failed to get DNS credentials for {certificate.domain}: {e}. The current "
                    "certificate is unaffected and keeps serving until it expires."
                )
                raise

        use_staging = os.getenv("FMX_LETSENCRYPT_STAGING", "").lower() in ("1", "true", "yes")
        if use_staging:
            self.output.print(
                "[fm.warn]Using Let's Encrypt STAGING server for renewal (test certificates)[/fm.warn]",
                emoji_code=":warning:",
            )

        ca_server = LETSENCRYPT_STAGING_SERVER if use_staging else LETSENCRYPT_PRODUCTION_SERVER
        # Same line as the issue path. Renewals are where it matters MOST: a leaked
        # FMX_LETSENCRYPT_STAGING quietly replaces a working certificate with an untrusted one.
        self.output.info(f"CA: {ca_server}")

        args = [
            "--home",
            str(self.acmesh_home),
            "--renew",
            "-d",
            certificate.domain,
            "--server",
            ca_server,
            "--force",
            "--debug",
        ]

        exit_code = self._stream_acmesh_command(
            args, env=env, show_live_output=True, timeout=ACMESH_ISSUE_TIMEOUT_SECONDS
        )

        if exit_code != 0:
            self.output.display_error(
                f"Certificate renewal failed for {certificate.domain}; the current certificate is "
                "unaffected and keeps serving until it expires. See the acme.sh output above for the cause."
            )
            return False

        cert_dir = self.acmesh_home / certificate.domain
        if not cert_dir.exists():
            cert_dir_ecc = self.acmesh_home / f"{certificate.domain}_ecc"
            if cert_dir_ecc.exists():
                cert_dir = cert_dir_ecc

        fullchain_path = cert_dir / "fullchain.cer"
        key_path = cert_dir / f"{certificate.domain}.key"

        if fullchain_path.exists() and key_path.exists():
            if test_ca:
                self.output.print(f"Certificate renewed (staging) for {certificate.domain}")
                self.output.print(
                    "[fm.warn]Skipped: Copying certificate files (test-CA rehearsal)[/fm.warn]",
                    emoji_code=":fast_forward:",
                )
                return True

            dest_dir = self.root_dir / certificate.domain
            dest_dir.mkdir(parents=True, exist_ok=True)

            dest_key = dest_dir / "key.pem"
            dest_fullchain = dest_dir / "fullchain.pem"

            shutil.copy(fullchain_path, dest_fullchain)
            shutil.copy(key_path, dest_key)

            self.output.info(f"Certificate renewed successfully for {certificate.domain}")
            return True

        self.output.display_error(
            f"acme.sh reported a successful renewal for {certificate.domain} but left no "
            f"certificate files in {cert_dir}; the previous certificate in "
            f"{self.root_dir / certificate.domain} was not replaced and keeps serving until it expires."
        )
        return False

    def remove_certificate(self, certificate: SSLCertificate) -> bool:
        """
        Remove certificate from acme.sh and service directory.

        Args:
            certificate: Certificate to remove

        Returns:
            True if removal succeeded, False otherwise
        """
        self.output.change_head(f"Removing SSL certificate for {certificate.domain}")

        args = ["--remove", "-d", certificate.domain]

        result = self._run_acmesh_command(args, timeout=ACMESH_REMOVE_TIMEOUT_SECONDS)

        cert_dir = self.root_dir / certificate.domain
        if cert_dir.exists():
            try:
                shutil.rmtree(cert_dir)
                self.output.info(f"Removed certificate directory: {cert_dir}")
            except Exception as e:
                self.output.display_error(f"Failed to remove directory {cert_dir}: {e}")

        # acme.sh --remove only renames the config to .conf.removed; it doesn't delete the directory.
        acmesh_internal_dir = self.acmesh_home / f"{certificate.domain}_ecc"
        if acmesh_internal_dir.exists():
            try:
                shutil.rmtree(acmesh_internal_dir)
                self.output.info(f"Removed acme.sh internal directory: {acmesh_internal_dir}")
            except Exception as e:
                self.output.warning(f"Failed to remove acme.sh directory {acmesh_internal_dir}: {e}")

        success = result.returncode == 0
        if not success:
            self.output.display_error(
                f"acme.sh refused to deregister {certificate.domain}: "
                f"{result.stderr.strip() or 'no output'}. The local certificate files are already "
                "removed, so this is harmless bookkeeping on acme.sh's side."
            )

        return success

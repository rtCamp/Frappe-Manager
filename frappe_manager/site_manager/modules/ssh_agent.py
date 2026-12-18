"""Host ssh agent forwarding for `fmx shell --ssh-agent`."""

import os
import platform
import stat
from pathlib import Path

from frappe_manager.exceptions import FrappeManagerException

CONTAINER_AGENT_SOCKET = "/fm-ssh-agent.sock"
CONTAINER_KNOWN_HOSTS = "/fm-known-hosts"
BENCH_KNOWN_HOSTS = "/workspace/.ssh/known_hosts"

# Docker Desktop and OrbStack both publish the host's agent here inside their VM. The Mac's own
# $SSH_AUTH_SOCK is NOT usable: it crosses the shared filesystem as a socket file that refuses
# every connection (measured on OrbStack against the bench image).
MAC_RUNTIME_AGENT_SOCKET = "/run/host-services/ssh-auth.sock"


class SSHAgentUnavailableError(FrappeManagerException):
    """No agent to forward; carries the operator-facing reason."""


def _host_agent_socket() -> str:
    if platform.system() == "Darwin":
        # Cannot be stat'd from macOS: the path exists inside the runtime's VM, not here.
        return MAC_RUNTIME_AGENT_SOCKET

    sock = os.environ.get("SSH_AUTH_SOCK")
    if not sock:
        raise SSHAgentUnavailableError(
            "no ssh agent in this shell (SSH_AUTH_SOCK is unset): start one with 'ssh-agent', or connect with 'ssh -A' to forward your own"
        )
    try:
        mode = Path(sock).stat().st_mode
    except OSError:
        raise SSHAgentUnavailableError(f"SSH_AUTH_SOCK points at {sock}, which does not exist") from None
    if not stat.S_ISSOCK(mode):
        # Docker would silently create a DIRECTORY at a missing mount source, so refuse here.
        raise SSHAgentUnavailableError(f"SSH_AUTH_SOCK points at {sock}, which is not a socket")
    return sock


def ssh_agent_run_args() -> list[str]:
    """`docker compose run` arguments that put the host's agent inside the container.

    Raises SSHAgentUnavailableError with a message to print as-is.
    """
    docker_host = os.environ.get("DOCKER_HOST", "")
    if docker_host.startswith(("ssh://", "tcp://")):
        # Bind mounts resolve on the daemon's host, so the socket forwarded would be the remote
        # machine's, never this one's.
        raise SSHAgentUnavailableError(
            f"DOCKER_HOST is {docker_host}: a forwarded agent cannot reach a remote daemon's containers"
        )

    args = [
        "--volume",
        f"{_host_agent_socket()}:{CONTAINER_AGENT_SOCKET}",
        "--env",
        f"SSH_AUTH_SOCK={CONTAINER_AGENT_SOCKET}",
    ]

    known_hosts = Path.home() / ".ssh" / "known_hosts"
    if known_hosts.is_file():
        # Second in the search list, so ssh still LEARNS into the bench's own file (first wins for
        # writes) while the host's entries stop the first clone failing host key verification.
        args += [
            "--volume",
            f"{known_hosts}:{CONTAINER_KNOWN_HOSTS}:ro",
            "--env",
            f"GIT_SSH_COMMAND=ssh -o 'UserKnownHostsFile={BENCH_KNOWN_HOSTS} {CONTAINER_KNOWN_HOSTS}'",
        ]

    return args

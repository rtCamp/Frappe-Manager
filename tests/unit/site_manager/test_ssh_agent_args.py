"""What `fmx shell --ssh-agent` mounts, and what it refuses to mount."""

import socket
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from frappe_manager.site_manager.modules import ssh_agent as agent_mod
from frappe_manager.site_manager.modules.ssh_agent import (
    BENCH_KNOWN_HOSTS,
    CONTAINER_AGENT_SOCKET,
    CONTAINER_KNOWN_HOSTS,
    MAC_RUNTIME_AGENT_SOCKET,
    SSHAgentUnavailableError,
    ssh_agent_run_args,
)


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(agent_mod.platform, "system", lambda: "Linux")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    return monkeypatch


def _live_socket() -> Path:
    # AF_UNIX paths cap near 100 bytes, well under pytest's tmp_path.
    short = Path(tempfile.mkdtemp(prefix="fmagent"))
    path = short / "agent.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    return path


def test_the_mac_uses_the_runtime_published_path_not_the_hosts_own_socket(monkeypatch, tmp_path):
    """The Mac's own $SSH_AUTH_SOCK crosses the shared filesystem as a socket that refuses every
    connection; only the path the container runtime publishes inside its VM answers."""
    monkeypatch.setattr(agent_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "never-used.sock"))
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    args = ssh_agent_run_args()

    assert f"{MAC_RUNTIME_AGENT_SOCKET}:{CONTAINER_AGENT_SOCKET}" in args
    assert f"SSH_AUTH_SOCK={CONTAINER_AGENT_SOCKET}" in args


def test_linux_mounts_the_live_session_socket(linux):
    """The forwarded socket's path changes at every login, so it is read now rather than recorded."""
    sock = _live_socket()
    linux.setenv("SSH_AUTH_SOCK", str(sock))

    assert f"{sock}:{CONTAINER_AGENT_SOCKET}" in ssh_agent_run_args()


def test_a_missing_agent_is_refused_rather_than_mounted(linux):
    linux.delenv("SSH_AUTH_SOCK", raising=False)

    with pytest.raises(SSHAgentUnavailableError, match="SSH_AUTH_SOCK is unset"):
        ssh_agent_run_args()


def test_a_path_that_is_not_a_socket_is_refused(linux, tmp_path):
    """Docker creates a DIRECTORY at a missing or wrong mount source, which would look like a
    working forward and fail only once ssh tried to use it."""
    plain = tmp_path / "not-a-socket"
    plain.write_text("")
    linux.setenv("SSH_AUTH_SOCK", str(plain))

    with pytest.raises(SSHAgentUnavailableError, match="not a socket"):
        ssh_agent_run_args()

    linux.setenv("SSH_AUTH_SOCK", str(tmp_path / "gone.sock"))
    with pytest.raises(SSHAgentUnavailableError, match="does not exist"):
        ssh_agent_run_args()


def test_a_remote_daemon_is_refused(linux):
    """A bind mount resolves on the daemon's host, so this would forward that machine's agent."""
    linux.setenv("SSH_AUTH_SOCK", str(_live_socket()))
    linux.setenv("DOCKER_HOST", "ssh://builder")

    with pytest.raises(SSHAgentUnavailableError, match="remote daemon"):
        ssh_agent_run_args()


def test_known_hosts_is_read_only_and_searched_after_the_benchs_own(linux, tmp_path):
    """First file in the list is where ssh WRITES, so the bench keeps learning hosts while the
    host's entries stop the first clone failing host key verification."""
    linux.setenv("SSH_AUTH_SOCK", str(_live_socket()))
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n")
    with patch.object(agent_mod.Path, "home", return_value=home):
        args = ssh_agent_run_args()

    assert f"{home}/.ssh/known_hosts:{CONTAINER_KNOWN_HOSTS}:ro" in args
    git_ssh = next(a for a in args if a.startswith("GIT_SSH_COMMAND="))
    assert f"UserKnownHostsFile={BENCH_KNOWN_HOSTS} {CONTAINER_KNOWN_HOSTS}" in git_ssh


def test_no_known_hosts_file_leaves_git_untouched(linux, tmp_path):
    """An operator with no known hosts gets ssh's own prompt, not an empty read-only mount."""
    linux.setenv("SSH_AUTH_SOCK", str(_live_socket()))
    with patch.object(agent_mod.Path, "home", return_value=tmp_path / "empty-home"):
        args = ssh_agent_run_args()

    assert not any(a.startswith("GIT_SSH_COMMAND=") for a in args)

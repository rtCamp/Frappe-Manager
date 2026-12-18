"""B251: fmx tells a permission problem from a dead daemon. The docker-group check judges
THIS SESSION's access (the kernel checks session groups on the socket, not /etc/group) and
prints the fix matching the failure: usermod for a user never added, re-login for a user
added after this session began."""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from frappe_manager.output_manager import set_global_output_handler
from frappe_manager.utils.docker import is_current_user_in_group

GID = 988


def _handler() -> MagicMock:
    handler = MagicMock(name="output_handler")
    set_global_output_handler(handler)
    return handler


def _linux(stack: ExitStack, *, uid=1000, gid=1000, groups=(), members=(), primary_gid=1000, group_exists=True):
    p = stack.enter_context
    p(patch("platform.system", return_value="Linux"))
    p(patch("os.getuid", return_value=uid))
    p(patch("os.getgid", return_value=gid))
    p(patch("os.getgroups", return_value=list(groups)))
    p(patch("pwd.getpwuid", return_value=MagicMock(pw_name="alice")))
    p(patch("pwd.getpwnam", return_value=MagicMock(pw_gid=primary_gid)))
    if group_exists:
        p(patch("grp.getgrnam", return_value=MagicMock(gr_gid=GID, gr_mem=list(members))))
    else:
        p(patch("grp.getgrnam", side_effect=KeyError("docker")))


def test_a_session_holding_the_group_gid_passes_silently():
    handler = _handler()
    with ExitStack() as stack:
        _linux(stack, groups=[GID])
        assert is_current_user_in_group("docker") is True
    handler.display_error.assert_not_called()


def test_root_passes_without_any_group():
    handler = _handler()
    with ExitStack() as stack:
        _linux(stack, uid=0)
        assert is_current_user_in_group("docker") is True
    handler.display_error.assert_not_called()


def test_a_user_never_added_is_told_the_usermod_command():
    handler = _handler()
    with ExitStack() as stack:
        _linux(stack)
        assert is_current_user_in_group("docker") is False
    message = handler.display_error.call_args[0][0]
    assert "sudo usermod -aG docker alice" in message


def test_a_user_added_after_login_is_told_to_relogin_not_usermod_again():
    handler = _handler()
    with ExitStack() as stack:
        _linux(stack, members=["alice"])
        assert is_current_user_in_group("docker") is False
    message = handler.display_error.call_args[0][0]
    assert "Log out and back in" in message
    assert "usermod" not in message


def test_a_missing_group_is_named_as_the_problem():
    handler = _handler()
    with ExitStack() as stack:
        _linux(stack, group_exists=False)
        assert is_current_user_in_group("docker") is False
    assert "does not exist" in handler.display_error.call_args[0][0]


def test_non_linux_always_passes():
    handler = _handler()
    with patch("platform.system", return_value="Darwin"):
        assert is_current_user_in_group("docker") is True
    handler.display_error.assert_not_called()

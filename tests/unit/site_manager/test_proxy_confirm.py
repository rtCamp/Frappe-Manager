"""`proxy_confirm.wait_for_proxy_upstream_ip`: the wait extracted out of `DeployOrchestrator` so
`fmx create`/`fmx start` can confirm the SHARED front proxy (`fm_nginx-proxy`) without pulling in
the whole deploy pipeline. Docker is never reached here: `proxy_vhost_text` is monkeypatched.
"""

import time
from unittest.mock import MagicMock

from frappe_manager.docker import DockerException, SubprocessOutput
from frappe_manager.site_manager.modules import proxy_confirm


def test_wait_returns_true_once_the_ip_is_present(monkeypatch):
    """The common case: the proxy already lists the IP as a live member of THIS domain's own
    upstream by the first poll."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: "upstream x { server 10.1.0.9:80; }")

    assert proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=True, deadline=5.0) is True


def test_wait_returns_true_once_the_ip_is_dropped():
    """The DROP side: ``present=False`` is satisfied by the IP's absence."""
    assert proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=False, deadline=5.0) is True


def test_wait_returns_false_on_timeout_without_raising(monkeypatch):
    """A proxy that never confirms must hand back False, not an exception: callers decide
    whether that is a warning or a hard failure."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: "nothing relevant here")

    result = proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=True, deadline=0.05, poll_interval=0.01)

    assert result is False


def test_a_read_failure_is_treated_as_absent_and_keeps_polling(monkeypatch):
    """A failed read (proxy container briefly unreachable) proves nothing either way, so it is
    NOT raised through -- the poll just continues until the deadline."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", MagicMock(side_effect=RuntimeError("no such container")))

    result = proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=True, deadline=0.05, poll_interval=0.01)

    assert result is False


def test_wait_ignores_the_ip_appearing_live_in_a_completely_different_benchs_upstream(monkeypatch):
    """S8 regression: `fm_nginx-proxy` is a SHARED singleton fronting every bench at once. A
    rolling swap's new replica must be confirmed against ITS OWN domain's upstream block, not
    against whatever the whole rendered file happens to contain -- the old `ip in config_text`
    whole-file search was satisfied by this exact shape and wrongly confirmed a replica nothing
    could route to."""
    rendered = "upstream x { server 127.0.0.1 down; }\nupstream some-other-bench.localhost { server 10.1.0.9:80; }"
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: rendered)

    result = proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=True, deadline=0.05, poll_interval=0.01)

    assert result is False


def test_wait_ignores_an_ip_that_is_merely_a_prefix_of_another_live_address(monkeypatch):
    """S8 regression: the OLD replica's address (`10.1.0.1`) is a plain string prefix of the NEW
    replica's own address (`10.1.0.15`) still live in the same upstream. The old whole-file
    substring search (`ip in config_text`) could not tell these apart, so a swap whose new
    replica the proxy never actually listed could still read as confirmed off the OLD replica's
    entry alone."""
    rendered = "upstream x { server 10.1.0.15:80; }"
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: rendered)

    result = proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.1", present=True, deadline=0.05, poll_interval=0.01)

    assert result is False


def test_container_network_ip_returns_the_address_on_the_named_network():
    docker = MagicMock()
    docker.container_inspect.return_value = {"fm-frontend-network": {"IPAddress": "10.1.0.9"}}

    assert proxy_confirm.container_network_ip(docker, "fm__x__nginx") == "10.1.0.9"


def test_container_network_ip_is_none_once_the_container_is_not_attached():
    docker = MagicMock()
    docker.container_inspect.return_value = {}

    assert proxy_confirm.container_network_ip(docker, "fm__x__nginx") is None


def test_container_network_ip_is_none_on_an_inspect_failure():
    """A failed inspect (container gone) proves no IP, not an error the caller must handle."""
    docker = MagicMock()
    docker.container_inspect.side_effect = RuntimeError("no such container")

    assert proxy_confirm.container_network_ip(docker, "fm__x__nginx") is None


def test_wait_for_proxy_text_returns_true_once_a_single_marker_is_present(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: "# www.example.com/\nupstream www.example.com { }")

    assert proxy_confirm.wait_for_proxy_text("# www.example.com/", deadline=5.0) is True


def test_wait_for_proxy_text_requires_every_marker_in_a_list(monkeypatch):
    """`domain add` can add several aliases in one call: all of them must show up, not just one."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: "# www.example.com/")

    result = proxy_confirm.wait_for_proxy_text(
        ["# www.example.com/", "# api.example.com/"], deadline=0.05, poll_interval=0.01
    )

    assert result is False


def test_wait_for_proxy_text_returns_false_on_timeout_without_raising(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: "nothing relevant here")

    result = proxy_confirm.wait_for_proxy_text(
        "ssl_certificate /etc/nginx/certs/x.com.crt;", deadline=0.05, poll_interval=0.01
    )

    assert result is False


def test_wait_for_proxy_text_treats_a_read_failure_as_absent_and_keeps_polling(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", MagicMock(side_effect=RuntimeError("no such container")))

    result = proxy_confirm.wait_for_proxy_text("# www.example.com/", deadline=0.05, poll_interval=0.01)

    assert result is False


def test_upstream_has_live_server_is_true_once_a_server_line_is_rendered():
    config = "# www.example.com/\nupstream www.example.com {\n    server 10.1.0.9:80;\n    keepalive 2;\n}\n"

    assert proxy_confirm.upstream_has_live_server(config, "www.example.com") is True


def test_upstream_has_live_server_is_false_for_a_header_comment_with_an_empty_block():
    """docker-gen can write the comment and `upstream {}` before the recreated container has an
    IP on the frontend network -- the comment alone is not proof anything is reachable."""
    config = "# www.example.com/\nupstream www.example.com {\n    keepalive 2;\n}\n"

    assert proxy_confirm.upstream_has_live_server(config, "www.example.com") is False


def test_upstream_has_live_server_is_false_when_the_domain_has_no_upstream_at_all():
    assert proxy_confirm.upstream_has_live_server("nothing relevant here", "www.example.com") is False


def test_upstream_has_live_server_is_false_for_nginx_proxys_own_down_fallback():
    """nginx-proxy/nginx-proxy#1105: an upstream with no live member is never left truly empty --
    docker-gen fills it with `server 127.0.0.1 down;` instead, which starts with `server ` exactly
    like a real member. Mistaking that placeholder for a live one is the same false "it's serving"
    verdict this function exists to avoid for the header-comment-only case."""
    config = "# www.example.com/\nupstream www.example.com {\n    # Fallback entry\n    server 127.0.0.1 down;\n}\n"

    assert proxy_confirm.upstream_has_live_server(config, "www.example.com") is False


def test_wait_for_proxy_upstream_live_returns_true_once_every_domain_has_a_member(monkeypatch):
    """`domain add` can add several aliases in one call: all of them must have a live member."""
    rendered = (
        "upstream www.example.com {\n    server 10.1.0.9:80;\n}\n"
        "upstream api.example.com {\n    server 10.1.0.9:80;\n}\n"
    )
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda timeout=None: rendered)

    result = proxy_confirm.wait_for_proxy_upstream_live(
        ["www.example.com", "api.example.com"], deadline=5.0
    )

    assert result is True


def test_wait_for_proxy_upstream_live_returns_false_while_the_upstream_is_still_empty(monkeypatch):
    monkeypatch.setattr(
        proxy_confirm, "proxy_vhost_text", lambda timeout=None: "upstream www.example.com {\n    keepalive 2;\n}\n"
    )

    result = proxy_confirm.wait_for_proxy_upstream_live("www.example.com", deadline=0.05, poll_interval=0.01)

    assert result is False


def test_wait_for_proxy_upstream_live_treats_a_read_failure_as_absent_and_keeps_polling(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", MagicMock(side_effect=RuntimeError("no such container")))

    result = proxy_confirm.wait_for_proxy_upstream_live("www.example.com", deadline=0.05, poll_interval=0.01)

    assert result is False


def test_proxy_vhost_text_leaves_a_normal_read_unbounded_by_default(monkeypatch):
    """No ``timeout`` given, none reaches the exec: a normal read is byte-identical to before
    this fix. Given one, it is forwarded, not swallowed."""
    captured = {}

    def fake_run_command_with_exit_code(full_cmd, **kwargs):
        captured.update(kwargs)
        return SubprocessOutput(["upstream x { server 10.1.0.9:80; }"], [], [], 0)

    monkeypatch.setattr(proxy_confirm, "run_command_with_exit_code", fake_run_command_with_exit_code)

    assert proxy_confirm.proxy_vhost_text() == "upstream x { server 10.1.0.9:80; }"
    assert captured["timeout"] is None

    proxy_confirm.proxy_vhost_text(timeout=3.0)
    assert captured["timeout"] == 3.0


def test_a_hung_exec_returns_not_served_within_the_deadline(monkeypatch):
    """The real bug: `docker exec`ing a paused `fm_nginx-proxy` blocks far longer than any
    deadline. This fake stands in for that -- it sleeps for whatever `timeout` reaches it, or
    10s if none does at all -- so a regression that drops the forwarded timeout makes this test
    run for seconds instead of finishing well under the 1s asserted below against a 0.2s deadline."""

    def fake_run_command_with_exit_code(full_cmd, *, timeout=None, **kwargs):
        time.sleep(timeout if timeout is not None else 10.0)
        raise DockerException(full_cmd, SubprocessOutput([], [], [], -9))

    monkeypatch.setattr(proxy_confirm, "run_command_with_exit_code", fake_run_command_with_exit_code)

    start = time.monotonic()
    result = proxy_confirm.wait_for_proxy_upstream_ip("x", "10.1.0.9", present=True, deadline=0.2, poll_interval=0.01)
    elapsed = time.monotonic() - start

    assert result is False
    assert elapsed < 1.0


def test_proxy_vhost_text_rejoins_lines_with_newlines_not_nothing(monkeypatch):
    """`out.stdout` is one element per line with the newline already stripped off by the reader
    thread that built it. Joining those elements on "" (the original bug) ran every line of the
    rendered config into its neighbour with no boundary left at all, so `_upstream_block`'s
    `"\\n}}"` search never matched and `upstream_has_live_server`'s `splitlines()` saw the whole
    remainder of the file as one line -- reporting not-live for a domain whose `server` line was
    sitting right there. Joining on "\\n" is what a real multi-line `cat` of the file looks like."""
    monkeypatch.setattr(
        proxy_confirm,
        "run_command_with_exit_code",
        lambda full_cmd, **kwargs: SubprocessOutput(
            ["upstream www.example.com {", "    server 10.1.0.9:80;", "}"], [], [], 0
        ),
    )

    assert proxy_confirm.proxy_vhost_text() == "upstream www.example.com {\n    server 10.1.0.9:80;\n}"


def test_wait_for_proxy_upstream_live_sees_a_live_member_on_the_first_real_read(monkeypatch):
    """End-to-end regression for the bug: a real `docker exec` reads the rendered config back as
    separate lines (one per element of `out.stdout`), with the alias's `server` line already
    present and ANOTHER domain's upstream block following right after it in the same file --
    exactly the Z43/H3/G8 CI shape. Before the `proxy_vhost_text` newline fix this returned False
    for the whole deadline because the missing line boundaries both swallowed the second domain's
    block into the first one's search and collapsed the block into a single unmatched line."""
    rendered_lines = [
        "# alias.example.com/",
        "upstream alias.example.com {",
        "    # Container: fm__bench__nginx",
        "    server 10.2.0.6:80;",
        "    keepalive 2;",
        "}",
        "",
        "# bench.localhost/",
        "upstream bench.localhost {",
        "    server 10.2.0.6:80;",
        "}",
    ]
    monkeypatch.setattr(
        proxy_confirm,
        "run_command_with_exit_code",
        lambda full_cmd, **kwargs: SubprocessOutput(rendered_lines, [], [], 0),
    )

    start = time.monotonic()
    result = proxy_confirm.wait_for_proxy_upstream_live("alias.example.com", deadline=5.0, poll_interval=0.01)
    elapsed = time.monotonic() - start

    assert result is True
    assert elapsed < 0.5

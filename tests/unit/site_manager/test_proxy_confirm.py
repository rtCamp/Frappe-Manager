"""`proxy_confirm.wait_for_proxy_ip`: the wait extracted out of `DeployOrchestrator` so `fmx
create`/`fmx start` can confirm the SHARED front proxy (`fm_nginx-proxy`) without pulling in the
whole deploy pipeline. Docker is never reached here: `proxy_vhost_text` is monkeypatched.
"""

from unittest.mock import MagicMock

from frappe_manager.site_manager.modules import proxy_confirm


def test_wait_returns_true_once_the_ip_is_present(monkeypatch):
    """The common case: the proxy already lists the IP by the first poll."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: "upstream x { server 10.1.0.9:80; }")

    assert proxy_confirm.wait_for_proxy_ip("10.1.0.9", present=True, deadline=5.0) is True


def test_wait_returns_true_once_the_ip_is_dropped():
    """The DROP side: ``present=False`` is satisfied by the IP's absence."""
    assert proxy_confirm.wait_for_proxy_ip("10.1.0.9", present=False, deadline=5.0) is True


def test_wait_returns_false_on_timeout_without_raising(monkeypatch):
    """A proxy that never confirms must hand back False, not an exception: callers decide
    whether that is a warning or a hard failure."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: "nothing relevant here")

    result = proxy_confirm.wait_for_proxy_ip("10.1.0.9", present=True, deadline=0.05, poll_interval=0.01)

    assert result is False


def test_a_read_failure_is_treated_as_absent_and_keeps_polling(monkeypatch):
    """A failed read (proxy container briefly unreachable) proves nothing either way, so it is
    NOT raised through -- the poll just continues until the deadline."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", MagicMock(side_effect=RuntimeError("no such container")))

    result = proxy_confirm.wait_for_proxy_ip("10.1.0.9", present=True, deadline=0.05, poll_interval=0.01)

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
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: "# www.example.com/\nupstream www.example.com { }")

    assert proxy_confirm.wait_for_proxy_text("# www.example.com/", deadline=5.0) is True


def test_wait_for_proxy_text_requires_every_marker_in_a_list(monkeypatch):
    """`domain add` can add several aliases in one call: all of them must show up, not just one."""
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: "# www.example.com/")

    result = proxy_confirm.wait_for_proxy_text(
        ["# www.example.com/", "# api.example.com/"], deadline=0.05, poll_interval=0.01
    )

    assert result is False


def test_wait_for_proxy_text_returns_false_on_timeout_without_raising(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: "nothing relevant here")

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


def test_wait_for_proxy_upstream_live_returns_true_once_every_domain_has_a_member(monkeypatch):
    """`domain add` can add several aliases in one call: all of them must have a live member."""
    rendered = (
        "upstream www.example.com {\n    server 10.1.0.9:80;\n}\n"
        "upstream api.example.com {\n    server 10.1.0.9:80;\n}\n"
    )
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", lambda: rendered)

    result = proxy_confirm.wait_for_proxy_upstream_live(
        ["www.example.com", "api.example.com"], deadline=5.0
    )

    assert result is True


def test_wait_for_proxy_upstream_live_returns_false_while_the_upstream_is_still_empty(monkeypatch):
    monkeypatch.setattr(
        proxy_confirm, "proxy_vhost_text", lambda: "upstream www.example.com {\n    keepalive 2;\n}\n"
    )

    result = proxy_confirm.wait_for_proxy_upstream_live("www.example.com", deadline=0.05, poll_interval=0.01)

    assert result is False


def test_wait_for_proxy_upstream_live_treats_a_read_failure_as_absent_and_keeps_polling(monkeypatch):
    monkeypatch.setattr(proxy_confirm, "proxy_vhost_text", MagicMock(side_effect=RuntimeError("no such container")))

    result = proxy_confirm.wait_for_proxy_upstream_live("www.example.com", deadline=0.05, poll_interval=0.01)

    assert result is False

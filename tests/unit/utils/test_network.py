"""Unit tests for Docker network utility helpers."""

import ipaddress
import json
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.utils import network


def make_docker(networks=None, inspects=None, containers=None):
    """Build a mock DockerClient.

    networks: names returned by network_ls()
    inspects: name -> IPAM config list (default network_inspect return)
    containers: name -> Containers dict (network_inspect with Containers format)
    """
    docker = MagicMock()
    docker.network_ls.return_value = networks or []

    def network_inspect(name, **kwargs):
        fmt = kwargs.get("format", "")
        if "Containers" in fmt:
            return (containers or {}).get(name, {})
        return (inspects or {}).get(name, [])

    docker.network_inspect.side_effect = network_inspect
    return docker


@pytest.mark.unit
class TestGetDockerNetworkSubnets:
    def test_parses_subnets(self):
        docker = make_docker(
            networks=["a", "b"],
            inspects={
                "a": [{"Subnet": "10.1.0.0/16"}],
                "b": [{"Subnet": "172.18.0.0/16"}],
            },
        )
        subnets = network.get_docker_network_subnets(docker=docker)
        assert ipaddress.IPv4Network("10.1.0.0/16") in subnets
        assert ipaddress.IPv4Network("172.18.0.0/16") in subnets

    def test_skips_networks_without_subnet(self):
        docker = make_docker(networks=["a"], inspects={"a": [{}]})
        assert network.get_docker_network_subnets(docker=docker) == []

    def test_skips_invalid_subnet(self):
        docker = make_docker(networks=["a"], inspects={"a": [{"Subnet": "not-a-subnet"}]})
        assert network.get_docker_network_subnets(docker=docker) == []


@pytest.mark.unit
class TestGetHostRoutedSubnets:
    def test_parses_link_scope_routes(self):
        routes = [{"dev": "eth0", "dst": "10.1.0.0/20"}, {"dev": "eth0", "dst": "default"}]
        with patch("frappe_manager.utils.network.subprocess.run") as run:
            run.return_value.stdout = json.dumps(routes)
            subnets = network.get_host_routed_subnets()
        assert subnets == [ipaddress.IPv4Network("10.1.0.0/20")]

    def test_skips_docker_owned_interfaces(self):
        routes = [
            {"dev": "docker0", "dst": "172.17.0.0/16"},
            {"dev": "br-abc123", "dst": "10.5.0.0/16"},
            {"dev": "vethabc123", "dst": "10.6.0.0/16"},
            {"dev": "eth0", "dst": "192.168.1.0/24"},
        ]
        with patch("frappe_manager.utils.network.subprocess.run") as run:
            run.return_value.stdout = json.dumps(routes)
            subnets = network.get_host_routed_subnets()
        assert subnets == [ipaddress.IPv4Network("192.168.1.0/24")]

    def test_returns_empty_when_ip_command_is_unavailable(self):
        with patch("frappe_manager.utils.network.subprocess.run", side_effect=FileNotFoundError):
            assert network.get_host_routed_subnets() == []

    def test_returns_empty_on_unparseable_output(self):
        with patch("frappe_manager.utils.network.subprocess.run") as run:
            run.return_value.stdout = "not json"
            assert network.get_host_routed_subnets() == []


@pytest.mark.unit
class TestFindAvailableSubnet:
    @pytest.fixture(autouse=True)
    def _no_host_routes(self, monkeypatch):
        # Hermetic: these tests pin Docker-network overlap behavior, not this machine's
        # own NIC. TestFindAvailableSubnetAgainstHostRoutes below covers the host-route path.
        monkeypatch.setattr(network, "get_host_routed_subnets", lambda: [])

    def test_prefers_10_1_when_free(self):
        assert network.find_available_subnet(used_subnets=[]) == ipaddress.IPv4Network("10.1.0.0/16")

    def test_skips_conflicting_preferred(self):
        used = [ipaddress.IPv4Network("10.1.0.0/16")]
        assert network.find_available_subnet(used_subnets=used) == ipaddress.IPv4Network("10.2.0.0/16")

    def test_finds_next_free_when_multiple_used(self):
        used = [ipaddress.IPv4Network("10.1.0.0/16"), ipaddress.IPv4Network("10.2.0.0/16")]
        assert network.find_available_subnet(used_subnets=used) == ipaddress.IPv4Network("10.3.0.0/16")

    def test_partial_overlap_counts_as_conflict(self):
        # A /24 inside 10.1 still conflicts with the /16 preferred subnet.
        used = [ipaddress.IPv4Network("10.1.5.0/24")]
        assert network.find_available_subnet(used_subnets=used) != ipaddress.IPv4Network("10.1.0.0/16")


@pytest.mark.unit
class TestFindAvailableSubnetAgainstHostRoutes:
    def test_a_host_route_overlapping_preferred_is_skipped(self, monkeypatch):
        # A GitHub Actions-style runner whose own NIC sits inside 10.1.0.0/20: no Docker
        # network claims 10.1.0.0/16, but the host route still must veto it.
        monkeypatch.setattr(
            network, "get_host_routed_subnets", lambda: [ipaddress.IPv4Network("10.1.0.0/20")]
        )
        assert network.find_available_subnet(used_subnets=[]) == ipaddress.IPv4Network("10.2.0.0/16")

    def test_a_clean_host_route_is_not_treated_as_a_conflict(self, monkeypatch):
        monkeypatch.setattr(
            network, "get_host_routed_subnets", lambda: [ipaddress.IPv4Network("192.168.1.0/24")]
        )
        assert network.find_available_subnet(used_subnets=[]) == ipaddress.IPv4Network("10.1.0.0/16")

    def test_host_route_and_docker_network_conflicts_both_count(self, monkeypatch):
        monkeypatch.setattr(
            network, "get_host_routed_subnets", lambda: [ipaddress.IPv4Network("10.1.0.0/20")]
        )
        used = [ipaddress.IPv4Network("10.2.0.0/16")]
        assert network.find_available_subnet(used_subnets=used) == ipaddress.IPv4Network("10.3.0.0/16")



@pytest.mark.unit
class TestGetIpsInUse:
    def test_extracts_ips_strips_prefix(self):
        docker = make_docker(
            containers={
                network.DEFAULT_NETWORK_NAME: {
                    "c1": {"IPv4Address": "10.1.0.2/16"},
                    "c2": {"IPv4Address": "10.1.0.3/16"},
                }
            }
        )
        used = network.get_ips_in_use_on_network(docker=docker)
        assert used == {"10.1.0.2", "10.1.0.3"}

    def test_empty_when_no_containers(self):
        docker = make_docker(containers={})
        assert network.get_ips_in_use_on_network(docker=docker) == set()


@pytest.mark.unit
class TestPickProxyIp:
    def test_picks_dot_two_when_free(self):
        docker = make_docker(containers={network.DEFAULT_NETWORK_NAME: {}})
        assert network.pick_proxy_ip("10.1.0.0/16", docker=docker) == "10.1.0.2"

    def test_skips_used_ips(self):
        docker = make_docker(
            containers={network.DEFAULT_NETWORK_NAME: {"c": {"IPv4Address": "10.1.0.2/16"}}}
        )
        assert network.pick_proxy_ip("10.1.0.0/16", docker=docker) == "10.1.0.3"


@pytest.mark.unit
class TestGetProxyIpOnFrontend:
    def test_returns_ip_on_matching_network(self):
        docker = MagicMock()
        docker.container_inspect.return_value = {
            network.DEFAULT_NETWORK_NAME: {"IPAddress": "10.1.0.2"},
            "bridge": {"IPAddress": "172.17.0.2"},
        }
        assert network.get_proxy_ip_on_frontend(docker=docker) == "10.1.0.2"

    def test_empty_when_not_on_network(self):
        docker = MagicMock()
        docker.container_inspect.return_value = {"bridge": {"IPAddress": "172.17.0.2"}}
        assert network.get_proxy_ip_on_frontend(docker=docker) == ""

    def test_empty_on_inspect_error(self):
        docker = MagicMock()
        docker.container_inspect.side_effect = RuntimeError("boom")
        assert network.get_proxy_ip_on_frontend(docker=docker) == ""


@pytest.mark.unit
class TestDetectRunningNetwork:
    def test_returns_none_when_no_network(self):
        docker = make_docker()
        assert network.detect_running_network(docker=docker) is None

    def test_returns_subnet_and_proxy_ip(self):
        docker = MagicMock()
        docker.network_inspect.return_value = [{"Subnet": "10.1.0.0/16"}]
        docker.container_inspect.return_value = {network.DEFAULT_NETWORK_NAME: {"IPAddress": "10.1.0.2"}}
        assert network.detect_running_network(docker=docker) == {
            "subnet_cidr": "10.1.0.0/16",
            "proxy_ip": "10.1.0.2",
        }

    def test_proxy_ip_empty_when_proxy_absent(self):
        docker = MagicMock()
        docker.network_inspect.return_value = [{"Subnet": "10.1.0.0/16"}]
        docker.container_inspect.return_value = {}
        assert network.detect_running_network(docker=docker) == {
            "subnet_cidr": "10.1.0.0/16",
            "proxy_ip": "",
        }


@pytest.mark.unit
class TestComputeNetworkConfig:
    def test_compute_network_config(self):
        docker = make_docker(containers={network.DEFAULT_NETWORK_NAME: {}})
        assert network.compute_network_config("10.1.0.0/16", docker=docker) == {
            "subnet_cidr": "10.1.0.0/16",
            "proxy_ip": "10.1.0.2",
        }


@pytest.mark.unit
class TestSharedNetworkHostRouteOverlaps:
    def _docker(self, frontend_subnet="10.1.0.0/16", backend_subnet="10.2.0.0/16"):
        docker = make_docker(
            inspects={
                network.DEFAULT_NETWORK_NAME: [{"Subnet": frontend_subnet}],
                network.DEFAULT_BACKEND_NETWORK_NAME: [{"Subnet": backend_subnet}],
            }
        )
        docker.container_inspect.return_value = {}
        return docker

    def test_overlap_detected(self, monkeypatch):
        # A host NIC inside 10.1.0.0/20 collides with the frontend network's 10.1.0.0/16.
        monkeypatch.setattr(
            network, "get_host_routed_subnets", lambda: [ipaddress.IPv4Network("10.1.0.0/20")]
        )
        docker = self._docker()
        assert network.shared_network_host_route_overlaps(docker=docker) == {
            network.DEFAULT_NETWORK_NAME: "10.1.0.0/16",
        }

    def test_overlap_not_detected(self, monkeypatch):
        # A host route elsewhere entirely does not flag either shared network.
        monkeypatch.setattr(
            network, "get_host_routed_subnets", lambda: [ipaddress.IPv4Network("192.168.1.0/24")]
        )
        docker = self._docker()
        assert network.shared_network_host_route_overlaps(docker=docker) == {}

    def test_never_warns_when_no_route_information_is_available(self, monkeypatch):
        # `get_host_routed_subnets` returns [] on anything but Linux with `ip` on PATH -- a host
        # that cannot be checked must never be reported as colliding, even though the frontend
        # network here WOULD overlap if routes were known.
        monkeypatch.setattr(network, "get_host_routed_subnets", list)
        docker = self._docker()
        assert network.shared_network_host_route_overlaps(docker=docker) == {}
        docker.network_inspect.assert_not_called()

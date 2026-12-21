"""
Docker network utility functions for CIDR selection and IP allocation.

Provides helpers to automatically find an available subnet and proxy IP
for the frontend-network, avoiding conflicts with existing Docker networks
and with the host's own routed subnets.
"""

import ipaddress
import json
import subprocess

from frappe_manager.docker.docker_client import DockerClient

PREFERRED_SUBNET = ipaddress.IPv4Network("10.1.0.0/16")
DEFAULT_PROXY_NAME = "fm_nginx-proxy"
DEFAULT_NETWORK_NAME = "fm-frontend-network"
DEFAULT_BACKEND_NETWORK_NAME = "fm-backend-network"
# Which `fm_config.network` field records each shared network's own subnet -- shared by the
# 1.0.0 migration's seed/overlap-warning steps and `fmx services info`, so a fix-by-hand
# message always names the field that is actually consulted.
SUBNET_FIELD_BY_NETWORK: dict[str, str] = {
    DEFAULT_NETWORK_NAME: "subnet_cidr",
    DEFAULT_BACKEND_NETWORK_NAME: "backend_subnet_cidr",
}


def get_docker_network_subnets(docker: DockerClient | None = None) -> list[ipaddress.IPv4Network]:
    """Scan all Docker networks and return their IPv4 subnets."""
    subnets: list[ipaddress.IPv4Network] = []
    if docker is None:
        docker = DockerClient()

    names = docker.network_ls()
    for name in names:
        configs = docker.network_inspect(name)
        if not configs or not isinstance(configs, list):
            continue
        for cfg in configs:
            if not isinstance(cfg, dict):
                continue
            subnet_str = cfg.get("Subnet")
            if subnet_str:
                try:
                    subnets.append(ipaddress.IPv4Network(subnet_str, strict=False))
                except ValueError:
                    continue

    return subnets


def get_host_routed_subnets() -> list[ipaddress.IPv4Network]:
    """The host's own directly-connected IPv4 subnets -- its real NIC, not a Docker bridge.

    A cloud-hosted CI runner's private NIC often lives inside 10.0.0.0/8, the same /8
    PREFERRED_SUBNET and its fallbacks draw from. `docker network inspect` only lists
    Docker's OWN networks, so a pool choice that collides with the host's real route still
    gets handed out: the kernel's longest-prefix-match then sends host-originated traffic
    for a container IP (docker-proxy's own dial to the published port's backend, in
    particular) out the real NIC instead of the bridge, and every request through that
    published port resets with no trace in the container's own logs. Returns [] on
    anything but Linux with `ip` on PATH -- including Docker Desktop's VM-isolated netns,
    where this collision cannot happen.
    """
    try:
        out = subprocess.run(
            ["ip", "-j", "route", "show", "scope", "link"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
        routes = json.loads(out)
    except Exception:
        return []

    subnets: list[ipaddress.IPv4Network] = []
    for route in routes if isinstance(routes, list) else []:
        if not isinstance(route, dict):
            continue
        dev = route.get("dev", "")
        if dev == "docker0" or dev.startswith("br-") or dev.startswith("veth"):
            continue
        dst = route.get("dst")
        if not dst or dst == "default":
            continue
        try:
            subnets.append(ipaddress.IPv4Network(dst, strict=False))
        except ValueError:
            continue

    return subnets


def shared_network_host_route_overlaps(
    network_names: tuple[str, ...] = (DEFAULT_NETWORK_NAME, DEFAULT_BACKEND_NETWORK_NAME),
    docker: DockerClient | None = None,
) -> dict[str, str]:
    """Which of fm's OWN shared networks are running on a subnet the host's kernel also routes
    directly -- the exact collision `find_available_subnet` now steers a NEW install away from
    (see its docstring), but a running network keeps whatever subnet it already has: detect and
    warn, never renumber, because a live network still has containers attached to it.

    Returns ``{network_name: subnet_cidr}`` for each network that both EXISTS (`docker network
    inspect` reports a subnet for it) and overlaps a host route. Empty when nothing overlaps --
    including when `get_host_routed_subnets` has no information to give (anything but Linux with
    `ip` on PATH): a host that cannot be checked must never be reported as colliding.
    """
    host_routes = get_host_routed_subnets()
    if not host_routes:
        return {}

    if docker is None:
        docker = DockerClient()

    found: dict[str, str] = {}
    for name in network_names:
        running = detect_running_network(name, docker=docker)
        if not running:
            continue
        try:
            subnet = ipaddress.IPv4Network(running["subnet_cidr"], strict=False)
        except ValueError:
            continue
        if any(subnet.overlaps(route) for route in host_routes):
            found[name] = running["subnet_cidr"]
    return found


def find_available_subnet(
    used_subnets: list[ipaddress.IPv4Network] | None = None,
    docker: DockerClient | None = None,
) -> ipaddress.IPv4Network:
    """
    Find a free /16 in 10.0.0.0/8 that doesn't overlap with any existing Docker network OR
    the host's own routed subnets (get_host_routed_subnets).

    Tries 10.1.0.0/16 first (most common), then scans 10.2.0.0/16 through 10.255.0.0/16.
    """
    if used_subnets is None:
        used_subnets = get_docker_network_subnets(docker=docker)
    all_used = list(used_subnets) + get_host_routed_subnets()

    if not any(PREFERRED_SUBNET.overlaps(u) for u in all_used):
        return PREFERRED_SUBNET

    for i in range(2, 256):
        candidate = ipaddress.IPv4Network(f"10.{i}.0.0/16")
        if not any(candidate.overlaps(u) for u in all_used):
            return candidate

    raise RuntimeError("No free /16 subnet found in 10.0.0.0/8")


def get_ips_in_use_on_network(
    network_name: str = DEFAULT_NETWORK_NAME,
    docker: DockerClient | None = None,
) -> set[str]:
    """Return the set of IPv4 addresses currently assigned on a Docker network."""
    used: set[str] = set()
    if docker is None:
        docker = DockerClient()

    containers = docker.network_inspect(network_name, format="{{json .Containers}}")
    if not containers:
        return used

    for c in containers.values():
        ip = c.get("IPv4Address", "")
        if ip:
            used.add(ip.split("/")[0])

    return used


def pick_proxy_ip(
    subnet_cidr: str,
    network_name: str = DEFAULT_NETWORK_NAME,
    docker: DockerClient | None = None,
) -> str:
    """
    Pick the first free IP address after the gateway (.1) on the given network.
    """
    net = ipaddress.IPv4Network(subnet_cidr, strict=False)
    used = get_ips_in_use_on_network(network_name, docker=docker)

    for offset in range(2, 255):
        candidate = str(net.network_address + offset)
        if candidate not in used:
            return candidate

    raise RuntimeError(f"No free IP address in {subnet_cidr} for proxy")


def detect_running_network(
    network_name: str = DEFAULT_NETWORK_NAME,
    proxy_container: str = DEFAULT_PROXY_NAME,
    docker: DockerClient | None = None,
) -> dict | None:
    """
    Detect the actual subnet and proxy IP from a running Docker network.

    Returns dict with 'subnet_cidr' and 'proxy_ip' if the network exists,
    or None if the network doesn't exist.
    """
    if docker is None:
        docker = DockerClient()

    configs = docker.network_inspect(network_name)
    if not configs or not isinstance(configs, list):
        return None

    subnet_cidr = configs[0].get("Subnet") if isinstance(configs[0], dict) else None
    if not subnet_cidr:
        return None

    proxy_ip = get_proxy_ip_on_frontend(network_name, proxy_container, docker=docker)

    return {"subnet_cidr": subnet_cidr, "proxy_ip": proxy_ip}


def compute_network_config(
    subnet_cidr: str,
    network_name: str = DEFAULT_NETWORK_NAME,
    docker: DockerClient | None = None,
) -> dict:
    """Compute the full network config dict (subnet + IP) given a CIDR."""
    return {
        "subnet_cidr": subnet_cidr,
        "proxy_ip": pick_proxy_ip(subnet_cidr, network_name, docker=docker),
    }


def get_proxy_ip_on_frontend(
    network_name: str = DEFAULT_NETWORK_NAME,
    proxy_container: str = DEFAULT_PROXY_NAME,
    docker: DockerClient | None = None,
) -> str:
    """
    Return the global proxy container's live IPv4 address on the frontend network.

    Reads the address straight from Docker so it stays correct even after the
    proxy is recreated. Returns "" if the proxy or network can't be inspected.
    """
    if docker is None:
        docker = DockerClient()
    try:
        net_info = docker.container_inspect(proxy_container, format="{{json .NetworkSettings.Networks}}")
    except Exception:
        return ""
    for net_name, cfg in (net_info or {}).items():
        if net_name == network_name:
            return cfg.get("IPAddress", "")
    return ""


def get_frontend_gateway(network_name: str = DEFAULT_NETWORK_NAME, docker: DockerClient | None = None) -> str:
    """The address a connection from THIS MACHINE arrives from, seen inside the proxy container.

    Docker preserves the source address of a remote client reaching a published port, but a
    connection originating on the host is source-NATed to the bridge's gateway. So a reverse proxy
    running on the same machine never appears as 127.0.0.1 to fm, whatever address it dialled --
    which is why "trust the local front" cannot be expressed as a loopback CIDR and has to be
    resolved from docker here.
    """
    if docker is None:
        docker = DockerClient()
    try:
        config = docker.network_inspect(network_name)
    except Exception:
        return ""
    for entry in config or []:
        gateway = entry.get("Gateway")
        if gateway:
            return str(gateway)
    return ""

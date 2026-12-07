"""Which containers a restart invocation names as its JSON targets (`_restart_targets`,
`_present_services`): one flag combination can mean several services, and whichever ones a
flag implies are narrowed to the services this particular bench's own compose files define --
a stripped-down bench missing a service (e.g. no socketio) must not claim to have restarted it.
"""

from unittest.mock import MagicMock

from frappe_manager.commands.restart import _present_services, _restart_targets


def _bench(main_services, *, worker_services=None):
    bench = MagicMock()
    bench.compose_file_manager.get_services_list.return_value = main_services
    if worker_services is None:
        bench.workers.compose_file_manager.exists.return_value = False
        bench.workers.compose_file_manager.get_services_list.return_value = []
    else:
        bench.workers.compose_file_manager.exists.return_value = True
        bench.workers.compose_file_manager.get_services_list.return_value = worker_services
    return bench


def test_present_services_narrows_to_known_main_and_worker_services():
    bench = _bench(["frappe", "nginx"], worker_services=["worker-a"])

    result = _present_services(bench, ["frappe", "socketio", "nginx", "worker-a", "ghost"])

    assert result == ["frappe", "nginx", "worker-a"]


def test_present_services_ignores_worker_names_when_the_worker_compose_does_not_exist():
    bench = _bench(["frappe"])
    bench.workers.compose_file_manager.get_services_list.return_value = ["worker-a"]

    result = _present_services(bench, ["frappe", "worker-a"])

    assert result == ["frappe"]


def test_web_targets_frappe_and_socketio_only_without_a_container_restart():
    bench = _bench(["frappe", "socketio", "nginx"])

    targets = _restart_targets(bench, web=True, workers=False, redis=False, nginx=False, use_container_restart=False)

    assert targets == ["frappe", "socketio"]


def test_web_container_restart_also_targets_nginx():
    """`--recreate`'s web leg restarts nginx too (it cached the addresses the recreate moves),
    so a web target list under a container restart must name nginx as well."""
    bench = _bench(["frappe", "socketio", "nginx"])

    targets = _restart_targets(bench, web=True, workers=False, redis=False, nginx=False, use_container_restart=True)

    assert targets == ["frappe", "socketio", "nginx"]


def test_redis_targets_both_redis_services():
    bench = _bench(["redis-cache", "redis-queue"])

    targets = _restart_targets(bench, web=False, workers=False, redis=True, nginx=False, use_container_restart=False)

    assert targets == ["redis-cache", "redis-queue"]


def test_workers_targets_schedule_plus_every_worker_compose_service():
    bench = _bench(["schedule"], worker_services=["worker-short", "worker-long"])

    targets = _restart_targets(bench, web=False, workers=True, redis=False, nginx=False, use_container_restart=False)

    assert targets == ["schedule", "worker-short", "worker-long"]


def test_workers_targets_just_schedule_when_there_is_no_separate_worker_compose():
    bench = _bench(["schedule"])

    targets = _restart_targets(bench, web=False, workers=True, redis=False, nginx=False, use_container_restart=False)

    assert targets == ["schedule"]


def test_nginx_flag_adds_nginx_once_even_when_the_web_recreate_already_named_it():
    bench = _bench(["frappe", "socketio", "nginx"])

    targets = _restart_targets(bench, web=True, workers=False, redis=False, nginx=True, use_container_restart=True)

    assert targets.count("nginx") == 1


def test_nginx_flag_alone_targets_only_nginx():
    bench = _bench(["frappe", "socketio", "nginx"])

    targets = _restart_targets(bench, web=False, workers=False, redis=False, nginx=True, use_container_restart=False)

    assert targets == ["nginx"]


def test_targets_are_narrowed_to_services_this_benchs_compose_actually_defines():
    """A bench without socketio (e.g. a stripped-down compose) must not claim to have
    restarted a container it never had."""
    bench = _bench(["frappe", "nginx"])  # no socketio

    targets = _restart_targets(bench, web=True, workers=False, redis=False, nginx=False, use_container_restart=False)

    assert targets == ["frappe"]


def test_no_flags_names_nothing():
    bench = _bench(["frappe", "socketio", "nginx", "redis-cache", "redis-queue", "schedule"])

    targets = _restart_targets(bench, web=False, workers=False, redis=False, nginx=False, use_container_restart=False)

    assert targets == []

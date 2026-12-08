"""fm runs a database server only when a site on this host lives on it.

A site records which engine it is on and whose server (`[sites."<site>".database]`), so the
host-wide answer is a SET of fm's own engines, read off disk. Each of fm's database services is
switched off with the `disabled` compose profile while its engine is absent from that set -- the
same mechanism that already suppresses a bench's own redis containers when it points at a redis
fm does not own.

What these tests defend is the DIRECTION of every uncertain answer. Running a database nobody
queries wastes memory; stopping one a site depends on takes that site down. So every case the
scan cannot read confidently answers "mariadb", the engine every bench predating this had, and
the answer comes from what is RECORDED, never from what happens to be running -- a stopped bench
still owns its schema.
"""

from pathlib import Path
from unittest import mock

import pytest
import typer

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.utils.datadir_park import write_marker

# A config that validates: `BenchConfig` is strict, and an incomplete one would answer through the
# unreadable branch rather than the branch each test means to exercise.
_BASE = 'name = "shop"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'

FM_MARIADB = _BASE + '[sites."shop.localhost"]\n'
FM_POSTGRES = _BASE + '[sites."shop.localhost".database]\ntype = "postgres"\n'
EXTERNAL_MARIADB = _BASE + '[sites."shop.localhost".database]\nhost = "db.example.com"\nname = "s"\n'
EXTERNAL_POSTGRES = (
    _BASE + '[sites."shop.localhost".database]\ntype = "postgres"\nhost = "pg.example.com"\nname = "s"\n'
)


@pytest.fixture
def benches_dir(tmp_path, monkeypatch):
    benches = tmp_path / "sites"
    benches.mkdir()
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)
    return benches


def _bench(benches_dir: Path, name: str, config_text: str | None) -> Path:
    """A bench directory as the scan recognises one: a docker-compose.yml plus its config."""
    path = benches_dir / name
    path.mkdir()
    (path / "docker-compose.yml").write_text("services: {}\n")
    if config_text is not None:
        (path / "bench_config.toml").write_text(config_text)
    return path


def _manager(tmp_path) -> ServicesManager:
    return ServicesManager(path=tmp_path / "services", output_handler=mock.MagicMock())


class TestWhichEnginesAreInUse:
    def test_a_host_with_no_benches_uses_none(self, benches_dir, tmp_path):
        assert _manager(tmp_path).engines_in_use() == set()

    def test_a_site_on_fms_mariadb_counts(self, benches_dir, tmp_path):
        _bench(benches_dir, "shop", FM_MARIADB)

        assert _manager(tmp_path).engines_in_use() == {"mariadb"}

    def test_a_site_on_fms_postgres_counts(self, benches_dir, tmp_path):
        """The reason this is a set rather than a boolean: a postgres-only host must run postgres
        and NOT mariadb, which one flag cannot say."""
        _bench(benches_dir, "shop", FM_POSTGRES)

        assert _manager(tmp_path).engines_in_use() == {"postgres"}

    def test_both_engines_can_be_in_use_at_once(self, benches_dir, tmp_path):
        _bench(benches_dir, "shop", FM_MARIADB)
        _bench(benches_dir, "blog", FM_POSTGRES)

        assert _manager(tmp_path).engines_in_use() == {"mariadb", "postgres"}

    @pytest.mark.parametrize("config", [EXTERNAL_MARIADB, EXTERNAL_POSTGRES])
    def test_a_site_on_someone_elses_server_counts_for_nothing(self, benches_dir, tmp_path, config):
        """Whose server, not which engine: an external postgres site is not a reason to run one."""
        _bench(benches_dir, "shop", config)

        assert _manager(tmp_path).engines_in_use() == set()

    def test_an_unreadable_config_answers_mariadb(self, benches_dir, tmp_path):
        """It may hold a site on fm's mariadb, and stopping a server under a live site is far worse
        than running one nobody uses, so every uncertainty resolves the safe way."""
        _bench(benches_dir, "broken", "this is not toml {{{")

        assert _manager(tmp_path).engines_in_use() == {"mariadb"}

    def test_a_missing_config_answers_mariadb(self, benches_dir, tmp_path):
        _bench(benches_dir, "shop", None)

        assert _manager(tmp_path).engines_in_use() == {"mariadb"}

    def test_a_bench_recording_no_sites_answers_mariadb(self, benches_dir, tmp_path):
        """What an unmigrated (pre-`[sites]`) config looks like from here, and mariadb is the only
        engine such a bench could have been on."""
        _bench(benches_dir, "old", 'name = "old"\n')

        assert _manager(tmp_path).engines_in_use() == {"mariadb"}

    def test_one_unreadable_bench_does_not_hide_the_others(self, benches_dir, tmp_path):
        """A broken neighbour must not switch off the engine a working bench is on."""
        _bench(benches_dir, "broken", "not toml {{{")
        _bench(benches_dir, "shop", FM_POSTGRES)

        assert _manager(tmp_path).engines_in_use() == {"mariadb", "postgres"}

    def test_a_directory_that_is_not_a_bench_is_ignored(self, benches_dir, tmp_path):
        """No docker-compose.yml, so not a bench: an archive folder must not pin an engine on by
        looking unreadable."""
        (benches_dir / "notabench").mkdir()

        assert _manager(tmp_path).engines_in_use() == set()

    def test_the_answer_ignores_whether_anything_is_running(self, benches_dir, tmp_path):
        """A stopped bench still owns its schema. Deciding on running containers would switch the
        server off while a bench was down and leave it unable to start again."""
        _bench(benches_dir, "shop", FM_MARIADB)

        manager = _manager(tmp_path)
        with mock.patch.object(ServicesManager, "is_service_running", return_value=False):
            assert manager.engines_in_use() == {"mariadb"}


class TestReconciling:
    """`docker compose` cannot address a service whose profile is inactive, and never stops one
    already running -- both learned from the redis side (update.py:463). So the profile flip is
    not enough on its own: the container has to be started or removed by name here.
    """

    def _manager(self, tmp_path, *, disabled: set[str], present=("mariadb", "postgres")):
        manager = _manager(tmp_path)
        manager.compose_file_manager = mock.MagicMock()
        manager.compose_file_manager.is_service_profile_disabled.side_effect = lambda s: s in disabled
        manager.compose_file_manager.get_services_list.return_value = list(present)
        manager.docker_client = mock.MagicMock()
        manager.database_manager = mock.MagicMock()
        return manager

    def test_an_unused_engine_is_switched_off_and_its_container_removed(self, tmp_path):
        manager = self._manager(tmp_path, disabled={"postgres"})

        manager.reconcile_database_services(set())

        manager.compose_file_manager.set_service_disabled.assert_called_once_with("mariadb", disabled=True)
        manager.docker_client.compose.rm.assert_called_once_with(services=["mariadb"], stop=True, force=True)

    def test_a_newly_used_engine_is_switched_on_and_started(self, tmp_path):
        """The profile must be cleared BEFORE the up, or compose ignores the service entirely."""
        manager = self._manager(tmp_path, disabled={"postgres"})

        manager.reconcile_database_services({"mariadb", "postgres"})

        manager.compose_file_manager.set_service_disabled.assert_called_once_with("postgres", disabled=False)
        assert manager.docker_client.compose.up.call_args.kwargs["services"] == ["postgres"]

    def test_switching_one_engine_on_does_not_switch_the_other_off(self, tmp_path):
        """Both may be in use at once, and a bench coming up on postgres must not take the mariadb
        its neighbour is serving from down with it."""
        manager = self._manager(tmp_path, disabled={"postgres"})

        manager.reconcile_database_services({"mariadb", "postgres"})

        manager.docker_client.compose.rm.assert_not_called()

    def test_an_already_correct_state_touches_nothing(self, tmp_path):
        """Called from the readiness path of every create, so the ordinary host must not rewrite
        its compose file or bounce its database on every command."""
        manager = self._manager(tmp_path, disabled={"postgres"})

        manager.reconcile_database_services({"mariadb"})

        manager.compose_file_manager.set_service_disabled.assert_not_called()
        manager.compose_file_manager.write_to_file.assert_not_called()
        manager.docker_client.compose.up.assert_not_called()
        manager.docker_client.compose.rm.assert_not_called()

    def test_a_caller_can_override_the_scan(self, tmp_path, benches_dir):
        """`fm create` enables the server before `bench new-site` reaches for it, at which point
        the site that needs it is not on disk yet and the scan would answer with the old set."""
        manager = self._manager(tmp_path, disabled={"postgres"})

        manager.reconcile_database_services({"postgres"})

        manager.compose_file_manager.set_service_disabled.assert_any_call("postgres", disabled=False)

    def test_a_pre_rename_host_with_no_mariadb_key_is_left_untouched(self, tmp_path):
        """A host still on 0.19.0/0.20.0 compose, or one a migration's rollback put back, carries
        `global-db`, not `mariadb` -- and the suppression profile is new as of the rename, so
        there is no `mariadb` entry here to flip. `fmx delete` reaches this on exactly that host
        (it now tolerates a broken host, skipping the gate that would otherwise refuse first), and
        this must not raise `ComposeServiceNotFound` for a key the compose file never had."""
        manager = self._manager(tmp_path, disabled=set(), present=("global-db", "nginx-proxy"))

        manager.reconcile_database_services(set())

        manager.compose_file_manager.set_service_disabled.assert_not_called()
        manager.docker_client.compose.rm.assert_not_called()

    def test_a_partly_created_bench_with_neither_engine_present_is_left_untouched(self, tmp_path):
        """A real state on a partly created install: the services directory exists but neither
        `mariadb` nor `postgres` (nor their pre-rename names) was ever added. Nothing to reconcile,
        and nothing to raise about."""
        manager = self._manager(tmp_path, disabled=set(), present=("nginx-proxy",))

        manager.reconcile_database_services({"mariadb"})

        manager.compose_file_manager.set_service_disabled.assert_not_called()
        manager.docker_client.compose.up.assert_not_called()

    def test_refuses_to_start_a_needed_engine_while_the_datadir_is_parked(self, tmp_path):
        """Reached from every `fmx create`/`fmx start` entrypoint check (migration commands
        skip this call) -- starting the newly-needed engine here is the same empty-database
        hazard `start_service` is guarded against."""
        manager = self._manager(tmp_path, disabled={"mariadb"})
        manager.path.mkdir(parents=True, exist_ok=True)
        write_marker(manager.path, engine="mariadb", parked_to=manager.path / "parked")

        with pytest.raises(typer.Exit):
            manager.reconcile_database_services({"mariadb"})

        manager.docker_client.compose.up.assert_not_called()


class TestStartingADisabledServiceExplicitly:
    """An explicit `fmx services start <service>` for a database service the `disabled` profile
    has switched off enables it and brings the container up, rather than refusing the way the
    autostart does when no bench asked for it -- not pinned on: the next reconcile that still
    finds no site using it switches it back off again, same as today.
    """

    def _manager(self, tmp_path):
        manager = _manager(tmp_path)
        manager.compose_file_manager = mock.MagicMock()
        manager.docker_client = mock.MagicMock()
        manager.wait_for_database_services = mock.MagicMock()
        return manager

    def test_enables_the_profile_and_starts_the_container(self, tmp_path):
        manager = self._manager(tmp_path)

        manager.start_disabled_database_service("mariadb")

        manager.compose_file_manager.set_service_disabled.assert_called_once_with("mariadb", disabled=False)
        manager.compose_file_manager.write_to_file.assert_called_once()
        assert manager.docker_client.compose.up.call_args.kwargs["services"] == ["mariadb"]

    def test_waits_for_readiness_so_a_crash_looping_start_is_not_reported_as_started(self, tmp_path):
        """Same readiness/crash-loop check `start_service` goes through: without this, an
        operator-requested `fmx services start mariadb` on an otherwise-empty host could claim
        success over a database still crash-looping."""
        manager = self._manager(tmp_path)

        manager.start_disabled_database_service("mariadb")

        manager.wait_for_database_services.assert_called_once_with(["mariadb"])

    def test_checks_the_postgres_datadir_major_before_starting(self, tmp_path):
        """The same guard `reconcile_database_services` runs for a newly-needed postgres: started
        against a datadir from another major it would crash-loop forever instead of serving."""
        manager = self._manager(tmp_path)
        manager.check_postgres_datadir_major = mock.MagicMock()

        manager.start_disabled_database_service("postgres")

        manager.check_postgres_datadir_major.assert_called_once()

    def test_refuses_while_the_datadir_is_parked(self, tmp_path):
        """A migration rollback moved mariadb's datadir aside and left this marker; an operator
        running `fmx services start mariadb` next is exactly the empty-database hazard B132
        named -- this must refuse instead of starting over the gap."""
        manager = self._manager(tmp_path)
        manager.path.mkdir(parents=True, exist_ok=True)
        write_marker(manager.path, engine="mariadb", parked_to=manager.path / "parked")

        with pytest.raises(typer.Exit):
            manager.start_disabled_database_service("mariadb")

        manager.docker_client.compose.up.assert_not_called()


class TestSharedServiceStartRace:
    """Two `fm create` runs on a host whose mariadb is not yet up both reach
    `reconcile_database_services` wanting the same container started. The per-service lock
    (`service_lock_scope`) serializes fm's own two processes, but a conflict can still land
    between them (compose is not atomic against a second compose process) -- so the loser's
    `compose up` must tell "the other half of my own start" apart from a stranger that
    happens to hold the same container name, by asking docker who the name actually belongs
    to.
    """

    def _manager(self, tmp_path):
        manager = _manager(tmp_path)
        manager.compose_file_manager = mock.MagicMock()
        manager.compose_file_manager.get_services_list.return_value = ["mariadb", "postgres"]
        manager.compose_file_manager.is_service_profile_disabled.return_value = True
        manager.docker_client = mock.MagicMock()
        manager.database_manager = mock.MagicMock()
        return manager

    def _conflict(self, container_name: str) -> DockerException:
        line = (
            f'Error response from daemon: Conflict. The container name "/{container_name}" is '
            f'already in use by container "deadbeef1234". You have to remove (or rename) that '
            f"container to be able to reuse that name."
        )
        return DockerException(
            ["docker", "compose", "up"],
            SubprocessOutput(stdout=[], stderr=[line], combined=[line], exit_code=1),
        )

    def _make_it_ours(self, manager, *, container_name: str, state: str = "running"):
        manager.compose_file_manager.get_container_names.return_value = {"mariadb": container_name}
        manager.docker_client.container_labels.return_value = {
            container_name: {"com.docker.compose.project.config_files": str(manager.compose_path)}
        }
        manager.docker_client.container_states.return_value = {container_name: state}

    def test_two_concurrent_starts_both_succeed(self, tmp_path):
        """The winner's `compose up` returns normally; the loser's hits the name conflict the
        winner just created and must still come back as a success, not propagate docker's
        raw refusal."""
        manager = self._manager(tmp_path)
        self._make_it_ours(manager, container_name="fm_mariadb")
        manager.docker_client.compose.up.side_effect = [None, self._conflict("fm_mariadb")]

        manager.reconcile_database_services({"mariadb"})  # the winner
        manager.reconcile_database_services({"mariadb"})  # the loser, racing in right after

        assert manager.docker_client.compose.up.call_count == 2
        assert "continuing" in manager.output.effect.call_args.args[0]

    def test_a_conflict_with_a_foreign_container_still_fails_with_a_clear_message(self, tmp_path):
        """A container that merely happens to hold the name -- not fm's own compose label on
        it -- must still refuse loudly: silently continuing here would leave `fm create` acting
        as if ITS mariadb was up when a stranger's container is squatting on the name."""
        manager = self._manager(tmp_path)
        manager.compose_file_manager.get_container_names.return_value = {"mariadb": "fm_mariadb"}
        manager.docker_client.container_labels.return_value = {"fm_mariadb": {}}  # no fm label at all
        manager.docker_client.compose.up.side_effect = self._conflict("fm_mariadb")

        with pytest.raises(typer.Exit):
            manager.reconcile_database_services({"mariadb"})

        message = manager.output.display_error.call_args.args[0]
        assert "fm_mariadb" in message
        assert "not fmx's own" in message

    def test_a_conflict_with_our_own_container_that_is_not_coming_up_still_fails(self, tmp_path):
        """Fm's OWN container, but exited rather than running or starting: the lock-and-tolerate
        path only forgives "the other half of my own start", not a stale container left by an
        unrelated earlier failure -- so this still refuses loudly rather than reporting success."""
        manager = self._manager(tmp_path)
        self._make_it_ours(manager, container_name="fm_mariadb", state="exited")
        manager.docker_client.compose.up.side_effect = self._conflict("fm_mariadb")

        with pytest.raises(typer.Exit):
            manager.reconcile_database_services({"mariadb"})

        assert "fm_mariadb" in manager.output.display_error.call_args.args[0]


class TestSharedServiceStartOffline:
    """mariadb/postgres are digest-pinned (templates/compose.images.yml), and `docker load` drops
    RepoDigests while keeping RepoTags -- so a preloaded air-gapped host's `_start_shared_service`
    must agree with `stock_image_present`'s paired-tag fallback instead of reaching for a
    registry that is not there to answer.
    """

    def _manager(self, tmp_path, *, image=None):
        manager = _manager(tmp_path)
        manager.compose_file_manager = mock.MagicMock()
        manager.compose_file_manager.get_services_list.return_value = ["mariadb", "postgres"]
        manager.compose_file_manager.is_service_profile_disabled.return_value = True
        manager.compose_file_manager.get_all_images.return_value = {
            "mariadb": image
            or {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"},
        }
        manager.docker_client = mock.MagicMock()
        manager.database_manager = mock.MagicMock()
        return manager

    def test_present_only_via_its_paired_tag_starts_without_any_pull(self, tmp_path):
        manager = self._manager(tmp_path)
        manager.docker_client.image_exists.side_effect = lambda ref: ref == "mariadb:11.8"
        manager.docker_client.image_repo_digests.return_value = []

        manager.reconcile_database_services({"mariadb"})

        manager.docker_client.compose.pull.assert_not_called()
        manager.docker_client.compose.up.assert_called_once_with(services=["mariadb"], detach=True, pull="never")

    def test_a_genuinely_missing_image_is_still_pulled(self, tmp_path):
        manager = self._manager(tmp_path)
        manager.docker_client.image_exists.return_value = False

        manager.reconcile_database_services({"mariadb"})

        manager.docker_client.compose.pull.assert_called_once_with(services=["mariadb"], stream=False)
        manager.docker_client.compose.up.assert_called_once_with(services=["mariadb"], detach=True, pull="never")

    def test_missing_and_offline_fails_with_the_clear_pull_cause_not_a_raw_docker_error(self, tmp_path):
        manager = self._manager(tmp_path)
        manager.docker_client.image_exists.return_value = False
        line = "dial tcp: lookup registry-1.docker.io: no such host"
        manager.docker_client.compose.pull.side_effect = DockerException(
            ["docker", "compose", "pull"],
            SubprocessOutput(stdout=[], stderr=[line], combined=[line], exit_code=1),
        )

        with pytest.raises(typer.Exit):
            manager.reconcile_database_services({"mariadb"})

        manager.docker_client.compose.up.assert_not_called()
        message = manager.output.display_error.call_args.args[0]
        assert "could not reach" in message
        assert "Conflict" not in message


class TestThePostgresMajorGuard:
    """Postgres has no equivalent of MariaDB's automatic datadir upgrade. Started against a
    datadir from another major it exits with "database files are incompatible with server", and
    `restart: always` turns that into a container that keeps coming back and never serves, with
    the real sentence buried in `docker logs`."""

    def _manager(self, tmp_path, *, on_disk: str | None, image: str):
        manager = _manager(tmp_path)
        manager.compose_file_manager = mock.MagicMock()
        manager.compose_file_manager.yml = {"services": {"postgres": {"image": image}}}
        manager.output = mock.MagicMock()
        manager.output.exit.side_effect = SystemExit(1)
        if on_disk is not None:
            marker = tmp_path / "services" / "postgres" / "data" / "pgdata" / "PG_VERSION"
            marker.parent.mkdir(parents=True)
            marker.write_text(f"{on_disk}\n")
        return manager

    def test_a_matching_major_starts(self, tmp_path):
        manager = self._manager(tmp_path, on_disk="17", image="postgres:17")

        manager.check_postgres_datadir_major()

        manager.output.exit.assert_not_called()

    def test_a_datadir_from_another_major_is_refused(self, tmp_path):
        manager = self._manager(tmp_path, on_disk="16", image="postgres:17")

        # The raise lives at the call site now, not inside the handler, so it is a typer.Exit
        # whether or not the handler is a mock.
        with pytest.raises(typer.Exit):
            manager.check_postgres_datadir_major()

        assert "16" in manager.output.display_error.call_args.args[0]

    def test_the_refusal_says_what_to_do(self, tmp_path):
        """There is no safe automatic move: going up a major is a dump by the OLD server and a
        restore into a new datadir, and fm must not do that silently on a start."""
        manager = self._manager(tmp_path, on_disk="16", image="postgres:17")

        # The raise lives at the call site now, not inside the handler, so it is a typer.Exit
        # whether or not the handler is a mock.
        with pytest.raises(typer.Exit):
            manager.check_postgres_datadir_major()

        message = manager.output.display_error.call_args.args[0]
        assert "Dump" in message

    def test_a_host_with_no_datadir_yet_is_not_refused(self, tmp_path):
        """First start on a fresh install: the datadir is what postgres is about to create."""
        manager = self._manager(tmp_path, on_disk=None, image="postgres:17")

        manager.check_postgres_datadir_major()

        manager.output.exit.assert_not_called()

    def test_a_minor_difference_is_not_a_mismatch(self, tmp_path):
        """`PG_VERSION` records the major alone, and an image tag may carry a minor. Comparing the
        whole strings would refuse every host on `postgres:17.2`."""
        manager = self._manager(tmp_path, on_disk="17", image="postgres:17.2")

        manager.check_postgres_datadir_major()

        manager.output.exit.assert_not_called()

    def test_a_digest_pinned_image_parses_to_its_real_major(self, tmp_path):
        """`postgres:18@sha256:...` puts a hex digest after the LAST colon. A naive
        `rpartition(":")` mistakes that hash for the major -- a value that can never equal
        `on_disk`, so the guard would refuse every digest-pinned host regardless of its actual
        major."""
        manager = self._manager(
            tmp_path,
            on_disk="18",
            image="postgres:18@sha256:" + "a" * 64,
        )

        manager.check_postgres_datadir_major()

        manager.output.exit.assert_not_called()

    def test_a_digest_pinned_mismatch_still_refuses(self, tmp_path):
        """The digest fix must not turn a real mismatch into silence."""
        manager = self._manager(
            tmp_path,
            on_disk="16",
            image="postgres:18@sha256:" + "a" * 64,
        )

        with pytest.raises(typer.Exit):
            manager.check_postgres_datadir_major()

        message = manager.output.display_error.call_args.args[0]
        assert "16" in message and "18" in message


class TestTheShippedServicesTemplate:
    """The rendered compose is the state of a host BEFORE anything reconciles it.

    A first install is performed by `fm create`, an observer, or a `services`/`self` command --
    every one of which is exempt from the reconcile pass, so whatever the template ships with is
    what the host runs until some later command happens not to be exempt.
    """

    @pytest.mark.parametrize("template", ["docker-compose.services.tmpl", "docker-compose.services.osx.tmpl"])
    def test_a_fresh_install_starts_no_database_server(self, tmp_path, template):
        """No bench exists yet, so nothing can be on either engine; `compose up` must bring up the
        proxy alone. mariadb shipped without the profile is what left one running on every new host."""
        from frappe_manager.docker import ComposeFile

        compose_path = tmp_path / "docker-compose.yml"
        ComposeFile(compose_path, template_name=template).write_to_file()
        rendered = ComposeFile(compose_path, template_name=template)

        assert rendered.is_service_profile_disabled("mariadb") is True
        assert rendered.is_service_profile_disabled("postgres") is True
        assert sorted(rendered.get_services_list(exclude_disabled=True)) == ["nginx-proxy"]


class TestARemovalAsksAgain:
    """The reconcile pass in `entrypoint_checks` runs at the START of a command, so a delete asks
    "does anything still need postgres?" while the bench it is about to remove is still on disk.
    The answer is always yes, and nothing asked again: deleting the last postgres site left its
    server running until some unrelated, non-exempt command happened to run.

    Widening the pass to observers is the wrong cure. Stopping is the dangerous half of reconcile
    -- getting a start wrong costs idle memory, getting a stop wrong is an outage under a site that
    is using it -- and `engines_in_use` reads sites off disk, so an observer running beside a
    create can read "nothing needs postgres" and stop a server that command is about to use. The
    command that MOVED the sites is the one that knows, which is where `fm create` already asks.
    """

    def test_deleting_a_bench_reconciles_after_the_removal(self):
        from frappe_manager.site_manager.bench_service import BenchService

        service = BenchService.__new__(BenchService)
        service.output = mock.MagicMock()
        service.services = mock.MagicMock(name="services_manager")
        bench = mock.MagicMock(name="Bench")
        bench.remove_bench.return_value = True
        service.get_bench = mock.MagicMock(return_value=bench)

        service.delete_bench("shop", yes=True, delete_fm_managed_db=True)

        service.services.reconcile_database_services.assert_called_once_with()

    def test_a_failed_removal_leaves_the_servers_alone(self):
        """Nothing left, so nothing to stop: reconciling on a refusal could stop a server whose
        site is still on disk."""
        from frappe_manager.site_manager.bench_service import BenchService

        service = BenchService.__new__(BenchService)
        service.output = mock.MagicMock()
        service.services = mock.MagicMock(name="services_manager")
        bench = mock.MagicMock(name="Bench")
        bench.remove_bench.return_value = False
        service.get_bench = mock.MagicMock(return_value=bench)

        service.delete_bench("shop", yes=True, delete_fm_managed_db=True)

        service.services.reconcile_database_services.assert_not_called()

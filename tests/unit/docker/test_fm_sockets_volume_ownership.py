"""The core bench compose OWNS `fm-sockets` (creates it, no `external:`); the workers compose
only REFERENCES it (`external: true`). That split is load-bearing, not incidental:

* Only the owner's `compose up` ever runs `prepareVolumes`/labels the volume as
  Docker Compose's own. A volume Compose didn't label prints, on every single later `up`
  that references it by the same literal name: `level=warning msg="volume ... already
  exists but was not created by Docker Compose. Use `external: true` ..."` -- Compose
  never relabels an already-adopted volume, so the warning never stops once triggered
  (docker/compose#8941's `warnUnmanagedVolumes`, keyed on the `com.docker.compose.project`
  label matching).
* This is exactly what an outside-compose creator breaks: a snapshot/restore harness that
  raw `docker volume create`s this volume at the right NAME, instead of letting compose
  make it, produces an unlabeled volume that then warns on every container recreate for
  the rest of that bench's life (CI: cases H4/H10, job 15a-surfaces-mount-dev). The fix is
  in the creator (`scripts/e2e/lane.sh`'s `_snap_restore_volumes`, which now provisions
  through `docker compose ... create` first) -- this test pins the template invariant that
  fix depends on, so nobody "fixes" the warning differently by flipping ownership here
  without updating that harness to match.

Workers' own `docker-compose.workers.tmpl` is rendered fresh (no shared name prefix
substitution happens before the volumes block is read back here), so the literal
`SITE_NAME_PREFIX` placeholder is asserted rather than a real bench name.
"""

from frappe_manager.docker.compose_file import ComposeFile

PREFIX_VOLUME_NAME = "fm__SITE_NAME_PREFIX__fm-sockets"


def test_core_compose_owns_fm_sockets(tmp_path):
    """The bench's own compose creates (and so labels) the volume: no `external` key."""
    cfm = ComposeFile(tmp_path / "docker-compose.yml", template_name="docker-compose.tmpl")

    volume = cfm.yml["volumes"]["fm-sockets"]

    assert volume["name"] == PREFIX_VOLUME_NAME
    assert "external" not in volume


def test_workers_compose_references_fm_sockets_as_external(tmp_path):
    """Workers never create it themselves -- they share the core's, by the same name."""
    cfm = ComposeFile(tmp_path / "docker-compose.workers.yml", template_name="docker-compose.workers.tmpl")

    volume = cfm.yml["volumes"]["fm-sockets"]

    assert volume["name"] == PREFIX_VOLUME_NAME
    assert volume["external"] is True


def test_every_bench_code_service_shares_the_one_socket_mount(tmp_path):
    """frappe/socketio/schedule all mount the SAME volume at the SAME path -- the mechanism
    the rolling-swap drain/takeover (see bench_orchestrator's "last-writer-wins" comments)
    and `fmx restart <service>` depend on to find one another's supervisord control socket."""
    cfm = ComposeFile(tmp_path / "docker-compose.yml", template_name="docker-compose.tmpl")

    for service in ("frappe", "socketio", "schedule"):
        assert "fm-sockets:/fm-sockets" in cfm.yml["services"][service]["volumes"]

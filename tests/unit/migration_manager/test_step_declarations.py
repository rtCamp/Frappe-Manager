"""The `@step` decorator declares what a step WOULD do; the executor turns every selected
migration's declarations into a plan. These tests pin the assembly rules from the design pages:
a declared step's rows, a non-running step's silence, and `untouched` as the complement of
`PLAN_AREAS` against what was actually declared this run.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migration_base import PLAN_AREAS, MigrationBase, declared_steps, step
from frappe_manager.migration_manager.migration_executor import MigrationExecutor
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager.plan import Fact, Hint, Plan


class _RenameStep(MigrationBase):
    version = Version("9.9.9")

    @step(area="compose", order=2, does="rename shared services", changes="service and network names", cost="brief restart")
    def _rename(self):
        pass


class _EngineLikeStep(MigrationBase):
    version = Version("9.9.9")

    @step(
        area="database",
        order=1,
        does="upgrade the engine",
        changes="the shared database engine",
        irreversible=True,
        undo="restore the backup",
        stops_benches=True,
        facts="_facts",
    )
    def _upgrade(self):
        pass

    def _facts(self):
        return [
            Fact("engine", "old -> new"),
            Fact(
                "backup",
                "2 GB",
                hints=(Hint(achieves="a faster restore", cost="1 GB free", action="--skip-db-backup"),),
            ),
        ]


class _SkippedStep(MigrationBase):
    version = Version("9.9.9")

    @step(area="database", order=1, does="upgrade the engine", facts="_facts")
    def _upgrade(self):
        pass

    def _facts(self):
        return None


class _BareDoesStep(MigrationBase):
    version = Version("9.9.9")

    @step(area="proxy", order=1, does="refresh the proxy access-log format")
    def _refresh(self):
        pass


class _NonDeclaringStep(MigrationBase):
    """No `@step` at all -- the shape of a migration whose `migrate_bench` is one opaque
    unit, same as a real `migrate_0_20_0`."""

    version = Version("9.9.1")


def _migration(cls, declares_every_step=True):
    """Fixtures claim complete declarations by default: `untouched` is only rendered by a
    migration that says every one of its steps carries one, so a fixture that wants to assert
    on that section has to make the claim a real migration would have to make."""
    migration = cls(output_handler=MagicMock())
    migration.declares_every_step = declares_every_step
    return migration


def _executor(migrations, on_failure="rollback", running=None, skip_backup=False, skip_db_backup=False):
    executor = MigrationExecutor.__new__(MigrationExecutor)
    executor.migrations = migrations
    executor.on_failure = on_failure
    executor.skip_backup = skip_backup
    executor.skip_db_backup = skip_db_backup
    return executor, running or []


def test_order_is_display_only_and_never_filters_what_declared_steps_returns():
    migration = _migration(_RenameStep)

    (declaration, facts_fn) = declared_steps(migration)[0]

    assert declaration.area == "compose"
    assert declaration.order == 2
    assert facts_fn is None


def test_a_declared_step_without_a_facts_companion_contributes_a_synthesized_row():
    executor, running = _executor([_migration(_RenameStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (compose,) = [s for s in plan.sections if s.name == "compose"]
    assert compose.facts[0].label == "rename shared services"
    assert "service and network names" in compose.facts[0].render()
    assert "brief restart" in compose.facts[0].render()
    (will_change,) = [s for s in plan.sections if s.name == "will change"]
    assert will_change.facts[0].label == "compose"


def test_a_step_with_no_changes_or_cost_adds_no_duplicate_row():
    """`does` already names the area once in `will change`; a step with nothing further to
    say (no `changes`, no `cost`) must not add a second row that just repeats that label as
    its own value."""
    executor, running = _executor([_migration(_BareDoesStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (proxy,) = [s for s in plan.sections if s.name == "proxy"]
    assert proxy.facts == []
    assert proxy.is_empty()
    (will_change,) = [s for s in plan.sections if s.name == "will change"]
    assert will_change.facts[0].label == "proxy"
    assert will_change.facts[0].render() == "refresh the proxy access-log format"


def test_a_step_whose_check_says_it_will_not_run_contributes_no_block_and_no_summary_row():
    executor, running = _executor([_migration(_SkippedStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    assert not any(s.name == "database" for s in plan.sections)
    assert not any(s.name == "will change" for s in plan.sections)
    (untouched,) = [s for s in plan.sections if s.name == "untouched"]
    assert "database" in [f.label for f in untouched.facts]


def test_untouched_lists_every_area_no_selected_step_declared():
    executor, running = _executor([_migration(_RenameStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (untouched,) = [s for s in plan.sections if s.name == "untouched"]
    untouched_areas = {f.label for f in untouched.facts}
    assert untouched_areas == set(PLAN_AREAS) - {"compose"}


def test_a_running_step_names_which_benches_go_down_and_from_which_step():
    executor, _ = _executor([_migration(_EngineLikeStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running=["shop"])

    (downtime,) = [s for s in plan.sections if s.name == "downtime"]
    assert "shop" in downtime.facts[0].render()
    assert "upgrade the engine" in downtime.facts[0].render()


def test_if_it_fails_names_the_current_on_failure_outcome_and_the_flag():
    executor, running = _executor([_migration(_RenameStep)], on_failure="archive")
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (section,) = [s for s in plan.sections if s.name == "if it fails"]
    rendered = " ".join(f.render() for f in section.facts)
    assert "set failed benches aside" in rendered
    assert "--on-failure" in rendered


def test_skip_db_backup_with_an_irreversible_database_step_adds_the_cannot_undo_sentence():
    executor, running = _executor([_migration(_EngineLikeStep)], skip_db_backup=True)
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (section,) = [s for s in plan.sections if s.name == "if it fails"]
    assert section.sentence is not None
    assert "cannot be undone" in section.sentence.text
    assert "--skip-db-backup" in section.sentence.text
    # The JSON document carries it too: `--dry-run --json` is read by agents, not only the card.
    doc_section = next(s for s in plan.document()["sections"] if s["name"] == "if it fails")
    assert doc_section["sentence"] == section.sentence.text


def test_skip_backup_also_triggers_the_cannot_undo_sentence():
    executor, running = _executor([_migration(_EngineLikeStep)], skip_backup=True)
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (section,) = [s for s in plan.sections if s.name == "if it fails"]
    assert section.sentence is not None


def test_without_skip_db_backup_the_sentence_is_omitted():
    executor, running = _executor([_migration(_EngineLikeStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (section,) = [s for s in plan.sections if s.name == "if it fails"]
    assert section.sentence is None


def test_skip_db_backup_without_an_irreversible_step_this_run_adds_no_sentence():
    """The flag alone proves nothing: a run with no database-engine step in scope has
    nothing the flag could make irreversible."""
    executor, running = _executor([_migration(_RenameStep)], skip_db_backup=True)
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (section,) = [s for s in plan.sections if s.name == "if it fails"]
    assert section.sentence is None


def test_dry_run_json_carries_the_same_facts_as_the_card_including_hints():
    executor, running = _executor([_migration(_EngineLikeStep)])
    plan = Plan("migration plan")

    executor._add_step_declarations(plan, running)

    (database,) = [s for s in plan.sections if s.name == "database"]
    backup_fact = next(f for f in database.facts if f.label == "backup")
    card_line = backup_fact.hints[0].render()
    doc_hint = plan.document()["sections"][
        [s["name"] for s in plan.document()["sections"]].index("database")
    ]["facts"][1]["hints"][0]

    assert "1 GB free" in card_line
    assert doc_hint == {"achieves": "a faster restore", "action": "--skip-db-backup", "cost": "1 GB free"}


class TestUntouchedIsEarned:
    """`untouched` is a PROMISE, and 1.0.0 rewrites every bench's compose from steps that carry
    no declaration. Listing an area because nobody declared it would tell an operator their
    benches are safe while the run is about to rewrite them.
    """

    def _executor(self, migration):
        from unittest.mock import MagicMock

        from frappe_manager.migration_manager.migration_executor import MigrationExecutor

        executor = MigrationExecutor.__new__(MigrationExecutor)
        executor.migrations = [migration]
        executor.on_failure = "rollback"
        executor.output = MagicMock()
        return executor

    def test_a_migration_that_declares_only_some_steps_prints_no_untouched_section(self):
        from frappe_manager.output_manager.plan import Plan

        migration = type("Partial", (), {"declares_every_step": False})()
        plan = Plan(title="t")
        self._executor(migration)._add_untouched_section(plan, {"database"})

        assert [s.name for s in plan.sections] == []

    def test_a_migration_that_declares_every_step_may_claim_the_rest_untouched(self):
        from frappe_manager.output_manager.plan import Plan

        migration = type("Complete", (), {"declares_every_step": True})()
        plan = Plan(title="t")
        self._executor(migration)._add_untouched_section(plan, {"database"})

        assert [s.name for s in plan.sections] == ["untouched"]


class TestPlanStepRows:
    """The numbered steps list behind both the card and the headline's "`N` steps" count --
    it must never show a migration's bare version standing in for an action, and it must
    agree with `will change`/`untouched` on whether a step runs THIS time, not just list
    every declaration regardless.
    """

    def test_a_non_declaring_migration_contributes_one_named_action_never_its_bare_version(self):
        executor, _ = _executor([_migration(_NonDeclaringStep, declares_every_step=False)])

        rows = executor._plan_step_rows()

        assert rows == [("apply the v9.9.1 migration", None)]
        assert all(description != "9.9.1" for description, _ in rows)

    def test_headline_count_and_list_length_always_agree(self):
        """A chain mixing a non-declaring and a fully-declaring migration: the headline's
        count is `len()` of the same rows the card lists, never the number of migrations."""
        executor, _ = _executor(
            [_migration(_NonDeclaringStep, declares_every_step=False), _migration(_RenameStep)]
        )

        rows = executor._plan_step_rows()

        assert len(rows) == 2  # 1 fallback row + 1 declared step, not 2 migrations' worth
        assert rows[1] == ("rename shared services", "brief restart")

    def test_a_step_whose_facts_say_it_will_not_run_is_absent_from_the_steps_list_too(self):
        """`will change`/`untouched` already skip a step whose own check returns None; the
        numbered list must agree, or a bench-tier plan can list an engine upgrade as a step
        while `untouched` claims the database area in the same breath."""
        executor, _ = _executor([_migration(_SkippedStep)])

        assert executor._plan_step_rows() == []

"""One structure, two renderers: a fact recorded on `Plan` must reach `render()` and `document()`
the same way. These tests pin the five vocabulary rules that keep the two forms from drifting.
"""

from rich.console import Console

from frappe_manager.output_manager.plan import File, Hint, Plan, Size


def _render_text(plan: Plan) -> str:
    console = Console(width=120, force_terminal=False, no_color=True)
    with console.capture() as captured:
        console.print(plan.render())
    return captured.get()


def test_empty_section_renders_nothing_in_either_form():
    # a section with no facts and no sentence never renders, and neither does its own heading
    plan = Plan("migration plan")
    plan.section("warnings")

    text = _render_text(plan)
    doc = plan.document()

    assert "warnings" not in text
    assert doc["sections"] == []


def test_byte_size_renders_formatted_in_card_and_as_integer_in_document():
    # the same recorded byte count becomes "11 GB" for a person and the raw integer for a machine
    plan = Plan("migration plan")
    plan.section("datadir").fact("backup", Size(11_811_160_064))

    text = _render_text(plan)
    fact = plan.document()["sections"][0]["facts"][0]

    assert "11 GB" in text
    assert fact["value"]["bytes"] == 11_811_160_064


def test_estimated_size_is_marked_in_both_renderers():
    # a sampled rather than measured size carries one `estimated` flag read by both forms
    plan = Plan("migration plan")
    plan.section("datadir").fact("backup", Size(11_811_160_064, estimated=True))

    text = _render_text(plan)
    fact = plan.document()["sections"][0]["facts"][0]

    assert "~11 GB" in text
    assert fact["value"]["estimated"] is True


def test_hint_appears_in_both_with_the_same_cost_string():
    # the bracketed cost shown on screen is the exact cost string the document carries
    plan = Plan("migration plan")
    plan.section("datadir").fact(
        "backup", "skipped", hints=[Hint(achieves="keep no copy", action="--skip-db-backup", cost="2m")]
    )

    text = _render_text(plan)
    hint = plan.document()["sections"][0]["facts"][0]["hints"][0]

    assert "--skip-db-backup  (2m)" in text
    assert hint["cost"] == "2m"


def test_plan_with_no_steps_omits_the_steps_section():
    # no steps recorded means no "steps" heading in the card and no "steps" key in the document
    plan = Plan("migration plan")
    plan.section("datadir").fact("backup", "kept")

    text = _render_text(plan)
    doc = plan.document()

    assert "steps" not in text
    assert "steps" not in doc


def test_hint_without_action_still_appears_in_document_but_not_in_card():
    # fmx has nothing to run, but an agent reading the document might act a different way
    plan = Plan("migration plan")
    plan.section("datadir").fact("backup", "kept", hints=[Hint(achieves="free space", cost="n/a", action=None)])

    text = _render_text(plan)
    hint = plan.document()["sections"][0]["facts"][0]["hints"][0]

    assert "free space" not in text
    assert hint == {"achieves": "free space", "action": None, "cost": "n/a"}


def test_hint_with_false_condition_is_omitted_from_card_but_kept_in_document():
    # condition gates the card only; the document describes the whole plan, paths not taken too
    plan = Plan("migration plan")
    plan.section("datadir").fact(
        "backup", "kept", hints=[Hint(achieves="reclaim disk", action="fmx prune", cost="1m", condition=False)]
    )

    text = _render_text(plan)
    hint = plan.document()["sections"][0]["facts"][0]["hints"][0]

    assert "fmx prune" not in text
    assert hint["action"] == "fmx prune"


def test_file_renders_name_and_size_and_documents_both():
    # a `file` is a name plus a size that may be estimated -- one fact, both forms
    plan = Plan("migration plan")
    plan.section("backup").fact("archive", File("db.sql.gz", Size(2_097_152)))

    text = _render_text(plan)
    fact = plan.document()["sections"][0]["facts"][0]

    assert "db.sql.gz" in text and "2 MB" in text
    assert fact["value"] == {"name": "db.sql.gz", "bytes": 2_097_152, "estimated": False}


def test_sentence_is_the_only_slot_for_a_fact_no_label_can_carry():
    # at most one sentence per section is enforced, not merely documented
    section = Plan("migration plan").section("notes").say("first")
    try:
        section.say("second")
    except AssertionError:
        return
    raise AssertionError("a second sentence on one section must not be accepted silently")


def test_warn_marks_a_gutter_glyph_in_the_card_and_a_level_in_the_document():
    # `.fact` default stays invisible in both forms; `.warn` must mark the row in both
    plan = Plan("migration plan")
    plan.section("workers").warn("workers", "interrupt in-flight jobs")

    text = _render_text(plan)
    (fact,) = plan.document()["sections"][0]["facts"]

    assert "⚠" in text
    assert fact["level"] == "warning"


def test_plain_fact_carries_no_level_key_at_all():
    # a reader filters on PRESENCE of `level`, not its value, so the common case omits the key
    plan = Plan("migration plan")
    plan.section("settings").fact("environment", "prod")

    (fact,) = plan.document()["sections"][0]["facts"]

    assert "level" not in fact


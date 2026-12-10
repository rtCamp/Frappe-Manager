from importlib import resources

from typer_examples import example

from frappe_manager.output_manager import get_global_output_handler


def _skill_markdown() -> str:
    # Read via importlib.resources, not a path relative to this file: an installed wheel has
    # no `frappe_manager/agent_skill/` guarantee through a plain filesystem join once the
    # package is zipped or vendored, and resources.files works either way.
    return resources.files("frappe_manager").joinpath("agent_skill", "SKILL.md").read_text(encoding="utf-8")


@example(
    "Copy fmx's agent skill into a Claude Code project",
    "> .claude/skills/fmx/SKILL.md",
    detail="Any coding agent reads the file for how to address a bench, read --json output and avoid the traps that act on the wrong site. Works the same for any other skill-reading harness: change the destination path.",
)
def skill() -> None:
    """Print fmx's agent skill as a single markdown file, frontmatter included.

    Pipe it straight into a skill directory your coding agent reads, such as .claude/skills/fmx/SKILL.md: the YAML frontmatter at the top is part of the contract, not a preamble to strip, and a harness that never sees it will not load the file.
    """
    output = get_global_output_handler()
    # One call for the whole file: data_raw's "exact bytes" contract holds for a single
    # multi-line write same as for many, and rstrip+emit reproduces the file's own single
    # trailing newline instead of doubling or dropping it.
    output.data_raw(_skill_markdown().rstrip("\n"))

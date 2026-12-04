"""The one structure both migration plans (`fm migrate`, `fm services migrate`) will be built
from: `render()` draws the card an operator reads, `document()` returns the payload that goes
inside the `--json` envelope. Both walk the same sections/facts/hints/files/steps, so a fact
recorded once reaches a human and a machine the same way -- there is no second place to remember
to update.

Vocabulary is fixed to five kinds on purpose: a plan needing a sixth has not decided what it is
saying, and every caller gets the same five choices instead of inventing a shape per command.
Lives beside `railcard` rather than in `migration_manager`: the migration commands render it
through `Card`; `fmx update` takes only `document()`, since its own card predates this module
and keeps its own hand-formatted lines. Three callers now, still not this module's home.
"""

from dataclasses import dataclass, field

from frappe_manager.output_manager import railcard

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")
# `Fact.before` must tell "this fact tracks no change" apart from "the recorded prior value IS
# None" (redis had no override before either) -- a plain `None` default cannot carry both, so
# it stays this sentinel instead.
_NO_BEFORE = object()


def format_bytes(size: int) -> str:
    value = float(size)
    unit = _UNITS[0]
    for unit in _UNITS:
        if value < 1024 or unit == _UNITS[-1]:
            break
        value /= 1024
    # Trailing zeros dropped rather than fixed at one decimal: "11 GB" reads as a count,
    # "11.0 GB" reads as a measurement with a digit nobody sampled.
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text} {unit}"


@dataclass(frozen=True)
class Size:
    """Bytes, kept as an integer so the document always carries the exact count; `estimated`
    marks a sampled rather than measured size. Both `render` and `document` read this one flag
    instead of each deciding separately whether the number is exact.
    """

    bytes: int
    estimated: bool = False

    def render(self) -> str:
        text = format_bytes(self.bytes)
        # "~" is the approximation marker `fm prune`/`fm services prune` already use for a
        # reclaimable total sampled rather than measured; reusing it keeps one meaning per glyph.
        return f"~{text}" if self.estimated else text

    def document(self) -> dict:
        return {"bytes": self.bytes, "estimated": self.estimated}


@dataclass(frozen=True)
class File:
    """vocabulary: `file` -- a name and a size that may be estimated."""

    name: str
    size: Size

    def render(self) -> str:
        return f"{self.name}  ({self.size.render()})"

    def document(self) -> dict:
        return {"name": self.name, **self.size.document()}


@dataclass(frozen=True)
class Hint:
    """vocabulary: `hint` -- hangs off a fact. `action` is a flag or a command, never prose.

    `action=None` means fmx itself has nothing to run for this, but the hint is still meaningful
    to a machine reader that might act a different way, so it stays in `document()` regardless.
    `condition` is the opposite axis -- whether the hint currently applies at all -- and gates
    `render()` only: a document already describes a whole plan including paths not taken, a card
    does not.
    """

    achieves: str
    cost: str
    action: str | None = None
    condition: bool = True

    def render(self) -> str | None:
        if not self.condition or not self.action:
            return None
        return f"{self.action}  ({self.cost})"

    def document(self) -> dict:
        return {"achieves": self.achieves, "action": self.action, "cost": self.cost}


@dataclass(frozen=True)
class Sentence:
    """vocabulary: `sentence` -- prose for a fact no label can carry."""

    text: str


@dataclass(frozen=True)
class Fact:
    """vocabulary: `fact` -- a label and a value, inside a named section.

    `before` is set only when this fact is itself a change: the value the run started from.
    Left at `_NO_BEFORE` the fact has no notion of change at all (container work, a warning
    line) -- a different state from "unchanged", which is `before == value` and is what
    `changed` names rather than a second field a caller could set inconsistently with the two
    values.
    """

    label: str
    value: "str | Size | File"
    hints: tuple[Hint, ...] = ()
    before: object = _NO_BEFORE
    # Rendered as a gutter glyph OUTSIDE the label column, so marked rows scan down the left
    # edge without breaking label alignment, and carried as a field in the document so a reader
    # filters on it instead of pattern-matching prose.
    level: str = "fact"

    def rendered_value(self) -> str:
        return self.value.render() if isinstance(self.value, (Size, File)) else self.value

    @property
    def changed(self) -> bool:
        return self.before is not _NO_BEFORE and self.before != self.rendered_value()

    def render(self) -> str:
        value = self.rendered_value()
        if self.before is _NO_BEFORE:
            return value
        return f"{self.before} -> {value}" if self.changed else f"already {value}"

    def document(self) -> dict:
        value = self.value.document() if isinstance(self.value, (Size, File)) else self.value
        doc = {"label": self.label, "value": value, "hints": [hint.document() for hint in self.hints]}
        if self.level != "fact":
            doc["level"] = self.level
        if self.before is not _NO_BEFORE:
            doc["before"] = self.before
            doc["changed"] = self.changed
        return doc


@dataclass(frozen=True)
class Step:
    """vocabulary: `step` -- a numbered row in an ordered list."""

    description: str
    cost: str | None = None

    def render(self) -> str:
        return f"{self.description}  ({self.cost})" if self.cost else self.description

    def document(self) -> dict:
        return {"description": self.description, "cost": self.cost}


@dataclass
class Section:
    """A named group of facts. Empty (no facts, no sentence) is a state the caller can reach by
    building a section and then deciding against adding anything to it -- `Plan` drops it and its
    heading rather than rendering a label over nothing.
    """

    name: str
    facts: list[Fact] = field(default_factory=list)
    sentence: Sentence | None = None

    def fact(
        self,
        label: str,
        value: "str | Size | File",
        hints: "list[Hint] | None" = None,
        before: object = _NO_BEFORE,
        level: str = "fact",
    ) -> "Section":
        self.facts.append(Fact(label, value, tuple(hints or ()), before, level))
        return self

    def warn(
        self,
        label: str,
        value: "str | Size | File",
        hints: "list[Hint] | None" = None,
    ) -> "Section":
        """A fact an operator must not miss INSIDE the block it belongs to, rather than in a
        `warning` section away from the rows that explain it."""
        return self.fact(label, value, hints, level="warning")

    def say(self, text: str) -> "Section":
        assert self.sentence is None, "at most one sentence per section"
        self.sentence = Sentence(text)
        return self

    def is_empty(self) -> bool:
        return not self.facts and self.sentence is None


@dataclass
class Plan:
    """A migration plan: a headline, named sections of facts, and an optional ordered step list.

    `from_version`/`to_version`/`services`/`benches` carry the same span and scope the card
    narrates (the title's arrow, the "scope" section's rows) a second way: as the flat shape
    `fmx migrate --dry-run --json` and `fmx services migrate --dry-run --json` have always
    returned. `document()` exposes them verbatim instead of a caller re-deriving an equivalent
    dict from the inputs that built this same `Plan`.
    """

    title: str
    summary: str = ""
    sections: list[Section] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    from_version: str | None = None
    to_version: str | None = None
    services: bool = False
    benches: list[dict] = field(default_factory=list)

    def section(self, name: str) -> Section:
        section = Section(name)
        self.sections.append(section)
        return section

    def step(self, description: str, cost: str | None = None) -> "Plan":
        self.steps.append(Step(description, cost))
        return self

    def render(self):
        card = railcard.Card(self.title, self.summary)
        for section in self.sections:
            if section.is_empty():
                continue
            card.section(section.name)
            for fact in section.facts:
                # The glyph sits in a fixed two-column gutter every row carries, marked or not:
                # rich markup inside a label would be counted by the card's own label-width
                # measurement and push every value right by the length of the tags.
                gutter = "⚠ " if fact.level == "warning" else "  "
                card.fact(f"{gutter}{fact.label}", fact.render())
                for hint in fact.hints:
                    line = hint.render()
                    if line is not None:
                        card.fact("  ", line)
            if section.sentence is not None:
                card.fact("  ", section.sentence.text)
        if self.steps:
            card.section("steps")
            for index, step in enumerate(self.steps, start=1):
                card.fact(f"{index}.", step.render())
        return card.render()

    def document(self) -> dict:
        sections = [
            {
                "name": section.name,
                "facts": [fact.document() for fact in section.facts],
                "sentence": section.sentence.text if section.sentence else None,
            }
            for section in self.sections
            if not section.is_empty()
        ]
        doc: dict = {"title": self.title, "summary": self.summary, "sections": sections}
        if self.steps:
            doc["steps"] = [step.document() for step in self.steps]
        # `from_version=None` is the signal this Plan was never given a migration span: the
        # generic shape (sections/steps only) stays generic instead of growing four keys that
        # are meaningless for a caller outside the two migration commands.
        if self.from_version is not None:
            doc["from_version"] = self.from_version
            doc["to_version"] = self.to_version
            doc["migrations"] = [step.description for step in self.steps]
            doc["services"] = self.services
            doc["benches"] = self.benches
        return doc

"""The destinations a record goes to. Each decides what the record means for its own medium."""

import logging
from datetime import datetime, timezone
from typing import Any, ClassVar, Protocol

from frappe_manager.output_manager.record import MASK, OutputRecord, is_secret_label, mask_value


class Sink(Protocol):
    def emit(self, record: OutputRecord) -> None: ...


_LEVELS = {
    "warning": logging.WARNING,
    "display_error": logging.ERROR,
    "error": logging.ERROR,
    "debug": logging.DEBUG,
}


class FileSink:
    """fm.log. Masks by field, which is only possible because it receives fields.

    The file is what an operator pastes into a bug report, so a credential that survives into it
    is reachable by everyone who reads the issue -- unlike the terminal, which is the operator's
    own screen and shows the real value on purpose.
    """

    def __init__(self, log_prefix: str = "[OUTPUT]") -> None:
        from frappe_manager.logger import get_logger

        self.logger = get_logger(component="output")
        self.log_prefix = log_prefix
        self._last_head: str | None = None

    def emit(self, record: OutputRecord) -> None:
        if record.kind == "change_head" and record.text == self._last_head:
            return
        if record.kind == "change_head":
            self._last_head = record.text

        body = self._render(record)
        if not body:
            return
        self.logger.log(_LEVELS.get(record.kind, logging.INFO), f"{self.log_prefix} {body}")

    def _render(self, record: OutputRecord) -> str:
        from frappe_manager.utils.helpers import redact_secrets_in_text

        if record.kind == "data":
            return f"DATA: {self._render_data(record.data)}"
        if record.kind == "start":
            return f"START: {redact_secrets_in_text(record.text)}"
        if record.kind == "change_head":
            return f"CHANGE_HEAD: {redact_secrets_in_text(record.text)}"
        if record.kind == "stop":
            return "STOP"
        return redact_secrets_in_text(record.text)

    def _render_data(self, data: Any) -> str:
        """Render a card here rather than reusing the terminal's rendering of it.

        Masking happens on the way in, while the card still holds (label, value) rows: once it is
        a line of text there is no field left to recognise.
        """
        data = _masked(data)
        if isinstance(data, str):
            return data
        if hasattr(data, "__rich__") or hasattr(data, "__rich_console__"):
            try:
                from rich.console import Console

                from frappe_manager.output_manager.console_singleton import _default_theme

                console = Console(width=120, no_color=True, force_terminal=False, theme=_default_theme())
                with console.capture() as capture:
                    console.print(data)
            except Exception:  # logging must never break the command
                return str(data)
            else:
                text = capture.get().rstrip()
                return f"\n{text}" if "\n" in text else text
        return str(data)


def _mask_fact(label: str, value: str) -> str:
    return MASK if is_secret_label(label) else mask_value(value)


def _as_data(data: Any) -> Any:
    """A payload a program can read, for the event stream only.

    `json.dumps(default=str)` turns anything it does not know into a repr, so a card or a rich
    table reached a consumer as `<rich.table.Table object at 0x...>`. A card knows its own
    shape; a Table does not expose one, so it degrades to its plain text rather than a repr.
    """
    from rich.console import Console

    from frappe_manager.output_manager.railcard import Card

    if isinstance(data, Card):
        return data.to_dict()
    if isinstance(data, list):
        return [_as_data(item) for item in data]
    if isinstance(data, dict | str | int | float | bool) or data is None:
        return data
    if hasattr(data, "__rich__") or hasattr(data, "__rich_console__"):
        console = Console(width=200, no_color=True, force_terminal=False)
        with console.capture() as capture:
            console.print(data)
        return capture.get().rstrip()
    return data


def _masked(data: Any) -> Any:
    """Credentials replaced, in a card by its labels and in a mapping by its keys.

    A mapping used to fall through untouched while the card view of the same facts was masked,
    so `fm auth status` wrote the real password into fm.log and the card beside it printed
    `password=***`. The masking has to recognise both shapes or it protects only the one the
    author happened to pick.
    """
    from frappe_manager.output_manager.railcard import Card

    if isinstance(data, Card):
        return data.masked(_mask_fact)
    if isinstance(data, dict):
        return {key: (MASK if isinstance(key, str) and is_secret_label(key) else _masked(value)) for key, value in data.items()}
    if isinstance(data, list):
        return [_masked(item) for item in data]
    return data


class EventSink:
    """One JSON object per line on stdout, naming what fm DID.

    The old vocabulary was a transcript of the display API -- seventeen types named after the
    methods that draw a terminal, two of them describing a spinner redrawing itself and two more
    announcing a prompt that cannot happen while a machine is reading. A reader could tell that
    something changed; to learn what, it had to match English.

    `run` is the correlation id the log already stamps on every line, and `cmd` is the same four
    characters the log line carries, so one run's file and stream join on either.
    """

    # Fields may be added and none renamed; TYPES may be added too, so a consumer must ignore an
    # event name it does not know rather than treat the line as malformed. `v` says nothing about
    # the vocabulary and is not bumped for a new type.
    SCHEMA_VERSION = 1
    # Declared, not inferred: the handler used to find this sink by probing for a private method,
    # which is the shape-guessing the split exists to remove and breaks the moment another sink
    # grows one.
    consumes_command_events = True

    def __init__(self, stream: Any) -> None:
        import time

        self.stream = stream
        self._open_step: str | None = None
        self._pending_close = False
        self._started = False
        self._started_at = time.monotonic()

    # Severity by event type, so a consumer filters on one field instead of OR-ing three shapes
    # (`error`, `step.finished ok=false`, `run.finished ok=false`). Terraform's stream does the
    # same with @level.
    _LEVELS: ClassVar[dict[str, str]] = {"error": "error", "warning": "warn"}

    _TEXT_FIELDS = ("text", "error", "step")

    def _write(self, event: str, **fields: Any) -> None:
        import json

        from rich.text import Text

        from frappe_manager.logger.ambient import current_context

        # Messages are written for a terminal and carry rich markup; a parser must not be handed
        # `[bold]` as part of the reason. The `--json` envelope already strips the same text
        # (main.py), and these events were the surface that did not.
        for key in self._TEXT_FIELDS:
            value = fields.get(key)
            if isinstance(value, str):
                fields[key] = Text.from_markup(value).plain

        # EVERY event carries its human message under `text`. Three events used to put it
        # somewhere else -- an error under `error`, a step under `step` -- so a reader asking
        # "what does this event say" had to know which of three keys applied, and one that
        # read only `text` silently matched nothing on exactly the events that matter. The
        # original keys stay beside it: this adds a way to read the stream, it removes none.
        if "text" not in fields:
            for key in ("error", "step"):
                value = fields.get(key)
                if isinstance(value, str):
                    fields["text"] = value
                    break

        run = current_context().correlation_id
        payload = {
            "event": event,
            # When, not just what: a saved stream carried one clock, `duration_ms` on the last
            # line, so a six-minute create could not be read afterwards for where the time went.
            # UTC with an explicit offset, since a run and the log it joins can cross hosts.
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run": run[:8] if run else None,
            "level": self._LEVELS.get(event, "info"),
            **{k: v for k, v in fields.items() if v is not None},
        }
        print(json.dumps(payload, default=str), file=self.stream, flush=True)

    def start_run(self, argv: str) -> None:
        """The first line declares the contract: fields may be added, none renamed."""
        if self._started:
            return
        self._started = True
        from frappe_manager.utils.helpers import get_current_fm_version

        self._write("run.started", v=self.SCHEMA_VERSION, fm=str(get_current_fm_version()), argv=argv)

    def _close_step(self, ok: bool) -> None:
        if self._open_step is None:
            return
        self._write("step.finished", step=self._open_step, ok=ok)
        self._open_step = None
        self._pending_close = False

    def _settle_pending(self, ok: bool) -> None:
        """Emit the close that `stop` deferred.

        A spinner stops BEFORE the failure is reported -- the error path stops it so the message
        does not land under a spinning line -- so deciding the outcome at `stop` time always read
        success, and the stream told a reader the failing step passed. The close is held until
        something settles it: the next step opening, an error, or the run ending.
        """
        if self._pending_close:
            self._close_step(ok)

    def emit(self, record: OutputRecord) -> None:
        if record.kind == "start":
            # A step is a SCOPE opening -- the 48 places fm starts a unit of work -- never one of
            # the 213 narration calls inside them. Deriving a step name from an English sentence
            # rots the first time somebody rewords one, and a polling wait that re-announces the
            # same phase every few seconds would emit hundreds of identical pairs.
            self._settle_pending(ok=True)
            self._close_step(ok=True)
            self._open_step = record.text
            self._write("step.started", step=record.text)
        elif record.kind == "stop":
            # Held, not written: the outcome is not known yet. See _settle_pending.
            if self._open_step is not None:
                self._pending_close = True
        elif record.kind == "data":
            self._settle_pending(ok=True)
            self._write("result", data=_as_data(_masked(record.data)))
        elif record.kind == "data_raw":
            # The caller's own result as exact text. It is still a result, so it rides the stream
            # as one rather than being written straight to stdout, which is what put non-JSON
            # lines into a JSONL stream in the first place.
            self._settle_pending(ok=True)
            self._write("result", text=record.text)
        elif record.kind == "effect":
            self._write("effect", text=record.text, changed=record.fields.get("changed", True))
        elif record.kind == "warning":
            self._write("warning", text=record.text)
        elif record.kind in ("error", "display_error"):
            self._settle_pending(ok=False)
            self._close_step(ok=False)
            self._write(
                "error",
                error=record.text,
                exception=record.fields.get("exception"),
                next=record.fields.get("next"),
                subject=record.fields.get("subject"),
                path=record.fields.get("path"),
            )
        elif record.kind == "step_noop":
            # A skipped step never opens a scope (its body never runs), so without this the
            # stream showed nothing at all for it -- a reader could not tell RAN from
            # SKIPPED-no-op, the same B149 distinction the − glyph makes on screen. The pair is
            # emitted whole: `noop` (and the reason) appear only here, never on a step that ran.
            self._settle_pending(ok=True)
            self._close_step(ok=True)
            self._write("step.started", step=record.text)
            self._write("step.finished", step=record.text, ok=True, noop=True, reason=record.fields.get("reason"))
        elif record.kind.startswith("command."):
            self._write(record.kind, **record.fields)

    def finish_run(self, ok: bool, code: int, duration_ms: int | None = None) -> None:
        import time

        # A step still held at the end takes the run's own verdict: nothing else will settle it.
        self._settle_pending(ok=ok)
        self._close_step(ok=ok)
        # Sent, not merely declared: a field the schema promises and never emits is worse than
        # an absent one, because a reader writes code against it.
        if duration_ms is None:
            duration_ms = int((time.monotonic() - self._started_at) * 1000)
        self._write("run.finished", ok=ok, code=code, duration_ms=duration_ms)

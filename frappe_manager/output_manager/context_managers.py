from contextlib import contextmanager

from frappe_manager.output_manager.base import OutputHandler


@contextmanager
def spinner(output: OutputHandler, text: str):
    output.start(text)
    try:
        yield output
    except KeyboardInterrupt as e:
        output.stop()
        # One Ctrl-C can unwind through several nested `spinner()` calls (a migration's own
        # per-step spinner inside a command's whole-run spinner, say) -- each one catches the
        # SAME exception instance as it propagates, so printing unconditionally here reported
        # one interrupt as two. Marking it on the instance is what lets only the innermost
        # catch -- the first to see it -- print, while outers still stop their own spinner.
        if not getattr(e, "fm_interrupt_reported", False):
            output.print("Operation cancelled by user", emoji_code=":no_entry:")
            e.fm_interrupt_reported = True
        raise
    except Exception:
        output.stop()
        raise
    else:
        output.stop()



@contextmanager
def temporary_stop(output: OutputHandler):
    was_active = output.is_spinner_active
    current_text = output._current_text

    if was_active:
        output.stop()

    try:
        yield
    finally:
        if was_active and current_text:
            output.start(current_text)



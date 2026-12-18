from frappe_manager.output_manager.rich_output import _fit_to_width, _progress_key

BAR = "Updating DocTypes: [=         ]  4%"
BAR_LATER = "Updating DocTypes: [========= ] 93%"


def test_redraws_of_one_bar_share_a_key():
    """Two frames of the same bar must be recognised as one line being redrawn: a child writes a
    bar with carriage returns, and the reader splits those exactly as newlines."""
    assert _progress_key(BAR) == _progress_key(BAR_LATER)


def test_distinct_steps_do_not_share_a_key():
    """Separate events must never collapse onto each other, which would hide work that happened."""
    assert _progress_key("Installing app erpnext") != _progress_key("Updating DocTypes: [=] 4%")


def test_a_line_with_nothing_stable_is_never_collapsed():
    """A line that begins with the moving part has no stable label, so it cannot be matched
    against its neighbour; returning None is what keeps it as its own row."""
    assert _progress_key("[====] 40%") is None
    assert _progress_key("12 files changed") is None


def test_an_over_long_line_keeps_its_moving_end():
    """These rows never wrap, so a bar truncated from the right shows only its first cell and
    reads as frozen for the whole step."""
    fitted = _fit_to_width(BAR_LATER, 24)

    assert fitted.endswith("93%")
    assert len(fitted) == 24


def test_a_line_that_fits_is_untouched():
    """No ellipsis on output that was already short enough."""
    assert _fit_to_width("Pull complete", 40) == "Pull complete"

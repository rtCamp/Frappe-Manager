"""Output STYLE profiles: the shape of fm's rendered views.

Orthogonal to the color theme (``output_manager.theme``): the theme decides what semantic
tokens look like; the style decides the LAYOUT and glyphs a view renders with.

Three styles, and they govern BOTH the cards (``fmx info``, ``fmx list``) and the help page, so
the two surfaces cannot drift into looking like different products:

``none``  no mark at the left edge at all, indentation only. The default.
``box``   a drawn border around each card or help group.
``rail``  a status-coloured ``┃`` down the left of each card or help group.

``ascii`` is deliberately NOT a fourth name. Nobody wants "ascii" as a taste; they want one of
the three above, and a terminal that cannot draw ``┃`` should degrade on its own rather than
print mojibake. So the glyphs fall back to 7-bit when the encoding cannot carry them.

Selection: ``FMX_STYLE`` env var wins over ``fm_config.toml [output] style`` wins over ``none``.
Views build ``railcard.Card`` objects and never branch on the style themselves.
"""

import os
import sys
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class OutputStyle:
    name: str
    card: str  # "rail" | "box" | "none"
    rail_active: str
    rail_inactive: str
    dot_ok: str
    dot_bad: str
    label_width: int = 9


STYLES: dict[str, OutputStyle] = {
    "none": OutputStyle(name="none", card="none", rail_active="", rail_inactive="", dot_ok="●", dot_bad="●"),
    "box": OutputStyle(name="box", card="box", rail_active="┃", rail_inactive="│", dot_ok="●", dot_bad="●"),
    "rail": OutputStyle(name="rail", card="rail", rail_active="┃", rail_inactive="│", dot_ok="●", dot_bad="●"),
}

_ASCII_FALLBACK = {"┃": "|", "│": "|", "●": "*"}

_active: OutputStyle | None = None


def _terminal_carries(glyphs: str) -> bool:
    """Whether stdout's encoding can actually write these characters.

    A 7-bit terminal, a redirect into a file opened with the wrong encoding, or a CI log turns
    ``┃`` into mojibake rather than failing, so the check is on the ENCODING, not on TERM.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        glyphs.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _degraded(style: OutputStyle) -> OutputStyle:
    if _terminal_carries(style.rail_active + style.rail_inactive + style.dot_ok + style.dot_bad):
        return style
    return replace(
        style,
        rail_active=_ASCII_FALLBACK.get(style.rail_active, style.rail_active),
        rail_inactive=_ASCII_FALLBACK.get(style.rail_inactive, style.rail_inactive),
        dot_ok=_ASCII_FALLBACK.get(style.dot_ok, style.dot_ok),
        dot_bad=_ASCII_FALLBACK.get(style.dot_bad, style.dot_bad),
    )


def set_output_style(name: str | None = None) -> None:
    """Resolve and pin the process-wide style (env > config > default)."""
    global _active  # noqa: PLW0603 -- process-wide render mode, set at bootstrap

    resolved = os.environ.get("FMX_STYLE") or name or "none"
    if resolved not in STYLES:
        raise ValueError(f"Unknown output style '{resolved}'. Available: {', '.join(sorted(STYLES))}.")
    _active = _degraded(STYLES[resolved])


def get_output_style() -> OutputStyle:
    if _active is None:
        set_output_style()
    assert _active is not None
    return _active

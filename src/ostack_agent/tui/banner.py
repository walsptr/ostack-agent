"""Launch banner of the ``ostack-agent`` chat (full-screen and line-based).

:func:`banner_lines` is pure: no I/O, no UI library, standard library only
(it imports nothing from the package, so :mod:`ostack_agent.agent_app` may
use it for the line-based chat). It never builds an ANSI escape sequence;
colors are the business of the full-screen application's style.

A terminal of at least :data:`FULL_COLUMNS` columns gets the
:data:`ASCII_ART` block, then ``ostack-agent <version>``, the status line,
the optional credential line and the tips line; a narrower one the compact
form without the art. Every line is cut to the width and holds no control character (line breaks,
tabs, ESC and any other non-printable character become spaces).
"""

from typing import List, Optional

PRODUCT = "ostack-agent"
# The smallest terminal width that gets the ASCII art.
FULL_COLUMNS = 80
# The width used when the given one is not a positive int.
DEFAULT_COLUMNS = 80
NOT_TEXT = "banner {name} must be a string"

# "ostack-agent", ASCII only, every line at most 79 characters, no trailing space.
ASCII_ART = (
    "             _                 _                                       _",
    "  ___   ___ | |_   __ _   ___ | | __         __ _   __ _   ___  _ __  | |_",
    " / _ \\ / __|| __| / _` | / __|| |/ / _____  / _` | / _` | / _ \\| '_ \\ | __|",
    "| (_) |\\__ \\| |_ | (_| || (__ |   < |_____|| (_| || (_| ||  __/| | | || |_",
    " \\___/ |___/ \\__| \\__,_| \\___||_|\\_\\        \\__,_| \\__, | \\___||_| |_| \\__|",
    "                                                   |___/",
)


def clean(text: str) -> str:
    """``text`` with every non-printable character (incl. ESC, tabs, line breaks) as a space."""
    return "".join(ch if ch.isprintable() else " " for ch in text)


def banner_lines(
    version: str, status: str, columns: int, tips: str, credential: Optional[str] = None
) -> List[str]:
    """The banner lines for a terminal of ``columns`` columns (see module doc).

    ``version``, ``status`` and ``tips`` must be strings (``TypeError``
    otherwise). ``credential`` None adds nothing; a string is one more line
    right after the status line (cleaned and cut like every other line);
    anything else is a ``TypeError``. ``columns`` that is not a positive int
    (also a bool) counts as :data:`DEFAULT_COLUMNS`.
    """
    for name, value in (("version", version), ("status", status), ("tips", tips)):
        if not isinstance(value, str):
            raise TypeError(NOT_TEXT.format(name=name))
    if credential is not None and not isinstance(credential, str):
        raise TypeError(NOT_TEXT.format(name="credential"))
    if not isinstance(columns, int) or isinstance(columns, bool) or columns <= 0:
        columns = DEFAULT_COLUMNS
    lines: List[str] = []
    if columns >= FULL_COLUMNS:
        lines.extend(ASCII_ART)
    lines.append(f"{PRODUCT} {version}")
    lines.append(status)
    if credential is not None:
        lines.append(credential)
    lines.append(tips)
    return [clean(line)[:columns] for line in lines]

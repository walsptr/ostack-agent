"""Pure OSC 52 clipboard sequence of the full-screen chat's ``/copy``.

:func:`osc52_sequence` turns a text into the one terminal escape sequence
``ESC ] 52 ; c ; <base64 of the UTF-8 text> BEL`` that asks the terminal to
put the text on the system clipboard. Only the base64 alphabet
(``A-Z a-z 0-9 + / =``) is ever between the fixed prefix and terminator, so
no control byte of the text can reach the terminal. Whether a terminal
supports OSC 52 cannot be detected (no query is sent): the caller always
sends it and offers ``/copy FILE.md`` as the fallback. No tmux/screen
passthrough is added.

Pure module: no I/O, no processes, no UI library.
"""

import base64
from typing import Optional

# Largest UTF-8 text sent through OSC 52 (many terminals cap the sequence).
MAX_COPY_BYTES = 64 * 1024
OSC52_PREFIX = "\x1b]52;c;"
OSC52_END = "\x07"
TEXT_NOT_STR = "text must be a string"


def osc52_sequence(text: str) -> Optional[str]:
    """The OSC 52 sequence that copies ``text``; None when empty or too large.

    ``text`` is encoded as UTF-8 (a lone surrogate becomes ``?``); None when
    that is empty or longer than :data:`MAX_COPY_BYTES`. TypeError when
    ``text`` is not a string.
    """
    if not isinstance(text, str):
        raise TypeError(TEXT_NOT_STR)
    data = text.encode("utf-8", errors="replace")
    if not data or len(data) > MAX_COPY_BYTES:
        return None
    return OSC52_PREFIX + base64.b64encode(data).decode("ascii") + OSC52_END

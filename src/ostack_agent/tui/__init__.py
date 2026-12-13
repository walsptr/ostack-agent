"""Full-screen chat of the ``ostack-agent`` application (M5).

Import direction: like ``agent/`` and ``agent_app``, this package is agent
application code. No read tool module (``cli``, ``api/``, ``platform/``,
``normalize``, ``cphealth``, ``readonly``, ``redact``, ``output``,
``config``, ``detect``, ``launcher``, ...) may import it; the tests enforce
it.

Modules:

- :mod:`ostack_agent.tui.view`: the pure chat view model (blocks, redacted
  display lines, command parsing); no I/O and no UI library.
- :mod:`ostack_agent.tui.markdown`: the pure markdown block styling of
  answer lines (headings, bullets, code blocks, quotes, rules); standard
  library only, no I/O and no UI library.
- :mod:`ostack_agent.tui.progress`: the pure progress line (ASCII spinner,
  elapsed time, phase) shown while a turn runs; no I/O and no UI library.
- :mod:`ostack_agent.tui.line_spinner`: the spinner of the line-based chat
  (one stderr line while a turn runs, only when stderr is a terminal and
  ``TERM`` is not ``dumb``; fixed phase, no ANSI escapes, erased before
  every other write); standard library only, no UI library.
- :mod:`ostack_agent.tui.input`: the pure input helpers (in-memory input
  history, slash-command completion, input height, placeholder); no I/O
  and no UI library.
- :mod:`ostack_agent.tui.clipboard`: the pure OSC 52 sequence of ``/copy``
  (base64 only, bounded); no I/O and no UI library.
- :mod:`ostack_agent.tui.controller`: the UI-less chat controller (input,
  turn thread, history, slash commands).
- :mod:`ostack_agent.tui.inline`: the pure parts of the inline chat (R5-6,
  ``OSTACK_AGENT_TUI=inline``): what to print into the scrollback, the live
  lines that fit, the mode from ``OSTACK_AGENT_TUI``; no I/O and no UI library.
- :mod:`ostack_agent.tui.selection`: the pure mouse selection of the
  full-screen chat pane (R5-7): drag state, highlight, selected text; no
  I/O and no UI library.
- :mod:`ostack_agent.tui.app`: the chat application, full-screen by default
  or inline (the only module that uses the optional UI library, inside
  its functions only).
- :mod:`ostack_agent.tui.run`: :func:`~ostack_agent.tui.run.run_tui`, the
  setup of ``ostack-agent [chat]`` with ``openai-compat`` before the screen
  opens; ``agent_cli`` imports it inside a function only.
"""

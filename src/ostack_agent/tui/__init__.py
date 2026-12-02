"""Full-screen chat of the ``ostack-agent`` application (M5).

Import direction: like ``agent/`` and ``agent_app``, this package is agent
application code. No read tool module (``cli``, ``api/``, ``platform/``,
``normalize``, ``cphealth``, ``readonly``, ``redact``, ``output``,
``config``, ``detect``, ``launcher``, ...) may import it; the tests enforce
it.

Modules:

- :mod:`ostack_agent.tui.view`: the pure chat view model (blocks, redacted
  display lines, command parsing); no I/O and no UI library.
"""

"""Agent core of the ``ostack-agent`` application (M5).

Import direction: modules in this package may import the read-only tool CLI
(:mod:`ostack_agent.cli`) and its helpers; no read tool module (``cli``,
``api/``, ``platform/``, ``normalize``, ``cphealth``, ``readonly``,
``redact``, ``output``, ``config``, ``detect``, ``rhoso_*``, ``launcher``)
may import this package. ``tests/test_agent_tools.py`` enforces it.

Nothing in this package starts a process: tools run in-process
(:mod:`ostack_agent.agent.tools`).

Modules:

- :mod:`ostack_agent.agent.tools`: the in-process ``ostack(argv)`` tool.
- :mod:`ostack_agent.agent.provider`: provider-neutral messages, stream
  events and the abstract :class:`~ostack_agent.agent.provider.Provider`.
- :mod:`ostack_agent.agent.loop`: :func:`~ostack_agent.agent.loop.run_turn`,
  the bounded agent loop (steps, timeout, cancel, tool calls).
- :mod:`ostack_agent.agent.prompt`: the fixed system prompt and the
  messages of a new conversation.
"""

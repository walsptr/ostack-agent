"""Agent core of the ``ostack-agent`` application (M5).

Import direction: modules in this package may import the read-only tool CLI
(:mod:`ostack_agent.cli`) and its helpers; no read tool module (``cli``,
``api/``, ``platform/``, ``normalize``, ``cphealth``, ``readonly``,
``redact``, ``output``, ``config``, ``detect``, ``rhoso_*``, ``launcher``)
may import this package. ``tests/test_agent_tools.py`` enforces it.

Nothing in this package starts a process: tools run in-process
(:mod:`ostack_agent.agent.tools`).
"""

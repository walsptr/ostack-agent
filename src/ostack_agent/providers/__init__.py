"""Concrete LLM providers for the agent loop (network I/O lives here, not in ``agent/``).

Read tool modules (``cli.py``, ``api/``, ``platform/``, ...) and the ``agent``
package never import this package.
"""

"""Allow ``python -m ostack_agent``."""

from ostack_agent.cli import app

if __name__ == "__main__":
    app(prog_name="ostack")

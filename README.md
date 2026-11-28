# OStack Agent

`ostack-agent` (OStack Agent) is a strictly read-only AI operations agent for
OpenStack. It helps operators analyze incidents, follow request IDs across
services, check control plane health and produce root cause analysis (RCA),
without ever changing the cloud. Target platforms: RHOSP 17.1, RHOSO 18 and
upstream kolla-ansible.

## Development

Requires Python 3.9 or newer.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
make check   # pytest, ruff check, ruff format --check, bandit
```

`make fmt` formats the code with ruff.

## Commands

The CLI is installed as `ostack-agent` with the alias `ostack`. Every command
accepts `--json`. All commands below are **stubs** for now: they print
"not implemented yet" to stderr and exit with code 2.

| Command | Purpose |
| --- | --- |
| `ostack detect` | detect the platform (stub) |
| `ostack info <resource> [id]` | resource info: server, hypervisor, service, agent, port, volume, quota (stub) |
| `ostack events server <id>` | instance actions including request_id (stub) |
| `ostack logs <service> [--req-id ID] [--since 1h] [--node N]` | normalized log search (stub) |
| `ostack cp-health` | control plane health summary (stub) |
| `ostack node <node> <check>` | whitelisted read-only node check (stub) |

`ostack --version` prints the installed version.

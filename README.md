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

## Read-only guard

`ostack_agent.readonly` is the single enforcement point for the read-only
rule. It is default-deny and has no bypass switch:

- `check_openstack_argv(argv)` allows only allowlisted `openstack` commands
  ending in `list` or `show` (e.g. `server show`, `server event list`,
  `compute service list`). Write verbs, `token issue`, credentials, consoles,
  `--private-key` and secret-bearing options such as `--os-password` are
  rejected. Global options must use the `--opt=value` form.
- `check_oc_argv(argv)` allows only `get`, `describe`, `logs`, `api-resources`
  and `version` as the first token. `exec`, `rsh`, `debug`, `apply`, ... and
  any read of secrets (`get secret`, `secret/x`, `pods,secrets`, `--raw`, `-f`)
  are rejected.
- `check_http_method(method)` allows only `GET` and `HEAD`.

Denied option groups include: file-based output (`-o *-file`, `go-template`,
`--template`, `-f`), kubeconfig/context switching (`--kubeconfig`, `--context`,
`--cluster`, `--user`, `--server`, `--as`), auth-url/endpoint override
(`--os-auth-url`, `--os-endpoint`, `--os-url`), log-file/debug (`--log-file`,
`--debug`) and watch/follow (`-w`, `--watch`, `-f`, `--follow`). `oc -o` accepts only
`wide`, `name`, `json`, `yaml`, `jsonpath=...` and `custom-columns=...`.

Every violation raises `ReadOnlyViolation` with a short message that never
echoes argv values.

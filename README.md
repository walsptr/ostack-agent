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

CI (`.github/workflows/ci.yml`, GitHub Actions) runs `make check` on every
push and pull request on Python 3.9 (`ubuntu-22.04`) and the latest stable
Python 3.13 (`ubuntu-latest`). The workflow has read-only repository
permissions and uses no secrets or cloud credentials.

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

## Configuration

`ostack_agent.config.load_config()` reads the first file found in this order:
an explicit path, `$OSTACK_CONFIG`, `./config.yaml`,
`~/.config/ostack-agent/config.yaml`. A missing explicit path or
`$OSTACK_CONFIG` target is an error; with no file at all the defaults are used
(`platform: auto`, no nodes). See `config.example.yaml`:

```yaml
platform: rhosp          # auto | rhosp | rhoso | kolla (config wins over detection)
cloud: overcloud-reader  # cloud name in clouds.yaml (reader application credential)
region: regionOne        # optional
ssh_user: ostack-ro
nodes:
  - name: overcloud-controller-0
    address: 192.0.2.10  # hostname, IPv4 or IPv6 only
    roles: [controller]
```

The file must not contain secrets: any key that looks like a password,
secret, token, key or credential is rejected. Authentication goes through
`clouds.yaml` or environment variables. Unknown keys, duplicate node names and
names or addresses that could be read as ssh options (leading `-`, `user@`,
spaces, shell characters) are rejected. Error messages never echo config
values or secret-looking keys (file paths may appear).
Not wired into the CLI yet.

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

## Secret redaction

Every command must pass its output through `ostack_agent.redact` before
printing: `redact_text(text)` for free text (log lines, CLI output, INI/YAML)
and `redact_obj(obj)` for parsed JSON/YAML (returns a redacted copy).

- Values of sensitive keys become `***` while the key name stays visible:
  `password`, `*_password`, `adminPass`, `passphrase`, `secret`, `token`,
  `api_key`, `private_key`, `*_secret_key`, `*encryption_key`, `kek`,
  `tls.key`, fernet keys, ...
- Kubernetes env entries whose `name` is such a key are redacted too
  (`name: OS_PASSWORD` / `value: ***`).
- URL credentials keep user and host (`rabbit://user:***@host:5672/`).
- `X-Auth-Token`, `X-Subject-Token` and `Authorization` headers, PEM private
  key blocks, Keystone fernet tokens and Ceph keyring keys are redacted.
- An unquoted `key = value` at the start of a line is redacted to the end of
  the line.

Hostnames and IPs are kept because they are needed for RCA.

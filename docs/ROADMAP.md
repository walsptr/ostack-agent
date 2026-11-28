# Roadmap

Target for the autonomous loop: **M0–M3** (MVP usable on RHOSP lab).
Change `TARGET` in docs/PROGRESS.md to extend.

## M0 — Scaffold & guardrails
- pyproject.toml (Python ≥3.9), `ostack-agent` + `ostack` console scripts (package `ostack_agent`), typer CLI skeleton
- config.py + `config.example.yaml` (platform, auth via clouds.yaml/app cred, nodes, ssh user)
- readonly.py with allowlist + tests proving write ops are rejected
- redact helper + tests
- tooling: ruff, pytest, bandit; `make check` runs all DoD checks
- GitHub Actions workflow running `make check`
Acceptance: `make check` green; `ostack --help` lists planned commands (stubs ok).

## M1 — Platform-agnostic OpenStack API layer
- `ostack info` for server, hypervisor, compute service, network agent, port, volume, quota
- `ostack events server <id>` with request_id per action
- compact text output + `--json`; tests with recorded fixtures (no live cloud needed)
Acceptance: all commands work against fixtures; output ≤ ~40 lines by default.

## M2 — RHOSP 17.1 adapter
- platform/base.py interface; platform/rhosp.py implementation
- `ostack logs` (grep by req-id, since, node; reads /var/log/containers/<svc>)
- `ostack cp-health` (pcs status, podman ps unhealthy, galera/rabbit summary)
- `ostack node` whitelisted checks
- node-wrapper/ostack-node-wrapper.sh (ForceCommand) + install doc + tests (bats or pytest+subprocess)
- normalize.py for RHOSP log formats
- detect.py: rhosp detection
- cp-health parser/verdict hardening (follow-up): cross-check the configured
  controllers against `pcmk.online` (count-based, crm_mon names may differ from
  ssh aliases); parser coverage for `Failed Fencing Actions:`, continuation
  lines, `Inactive Resources:` and clone `Stopped: [ ... ]`; `RemoteOFFLINE` /
  `GuestOFFLINE` node states; podman `Up ... (starting)` as its own count;
  the 300-character per-line clip of `cp` output (long failed-action lines)
Acceptance: fixture-based tests pass; wrapper rejects non-whitelisted input.

## M3 — Skills (MVP end-to-end)
- .claude/skills/openstack-info, trace-request-id, check-control-plane, openstack-rca
- openstack-rca: workflow (symptoms → timeline → hypotheses → evidence → conclusion),
  RCA report template, references/rhosp.md
- README: setup on director/bastion, reader app credential with GET access rules, ssh wrapper
Acceptance: skills only reference `ostack` commands; a documented manual test scenario
(e.g. instance stuck in ERROR / No valid host) is walkable end-to-end with fixtures.

## M4 — RHOSO 18 adapter
- platform/rhoso.py: oc logs, CR status (OpenStackControlPlane, DataPlaneNodeSet), EDPM ssh
- RBAC doc: ServiceAccount with view + pods/log, no exec, no secrets
- references/rhoso.md, detection, fixtures

## M5 — Upstream kolla-ansible adapter
- platform/kolla.py, /var/log/kolla, sudoers whitelist doc, references/kolla.md

## M6 — Headless alert RCA
- `runner/alert-rca.sh`: Alertmanager webhook payload → `claude -p` with openstack-rca skill
  → markdown report saved to reports/; runs in sandbox with reader creds only

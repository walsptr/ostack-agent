---
name: openstack-rca
description: >-
  Root cause analysis (RCA) of an OpenStack incident (RHOSP 17.1 first) with
  the read-only ostack CLI: collect symptoms, build a UTC timeline, weigh
  hypotheses against evidence from ostack output and write an RCA report.
  Use when the operator reports an incident or an alert, an instance in
  ERROR, a failed boot, resize, migrate or volume attach, "No valid host",
  or asks "why did ... fail" for something broader than one request ID.
  Not for plain information questions (use openstack-info), a single known
  req-... ID (use trace-request-id) or a control plane health check alone
  (use check-control-plane).
---

# openstack-rca

Find the most likely root cause of an incident and prove it with output of
`ostack` commands. This agent is strictly read-only: never offer to restart,
retry, reset, migrate, delete, enable or change anything. Actions belong to
the operator; list them only under "Operator actions (not performed by the
agent)" in the report.

Only run the `ostack` commands shown here. Never ssh to nodes or call any
other command line client. When another skill fits a step, follow it:
`trace-request-id` for one request ID, `check-control-plane` for cluster
health, `openstack-info` for resource details.

## 0. Platform

```bash
ostack detect
```

For `platform: rhosp` read `references/rhosp.md` (node roles, log services,
pacemaker bundles, common failure patterns). For `platform: rhoso` read
`references/rhoso.md` and use its tables instead: control plane pod logs
and CR status; `nova-compute` logs and node checks only on EDPM nodes (role
`edpm`); other EDPM logs are Unknown, never ruled out. Any other platform (not
`rhosp` or `rhoso`) is not supported yet: say so, collect the step 1
symptoms only and stop.

## 1. Symptoms

Write down what the operator saw, in their words, then confirm it:

```bash
ostack info server <server>
ostack events server <server>
ostack info service
ostack info agent
```

Note the affected resources (server, host, volume, port, project), the first
and last time the problem was seen (UTC) and how many users or resources are
hit. If many API calls fail at once, run the `check-control-plane` skill first:

```bash
ostack cp-health
```

## 2. Timeline

Take the failing action's `request_id` and `start_time` from
`ostack events server <server>` and follow the `trace-request-id` skill:

```bash
ostack logs nova-api --req-id <req-id> --since <window>
ostack logs nova-conductor --req-id <req-id> --since <window>
ostack logs nova-compute --req-id <req-id> --since <window> --node <node>
```

Without a request ID, search a service around the incident time:

```bash
ostack logs <service> --since <window>
ostack logs <service> --since <window> --node <node>
```

Merge all lines into one timeline in UTC, oldest first, and mark the first
`ERROR` and the first `WARNING`. Choose `--since` to cover the incident
start with some margin (at most `30d`).

## 3. Hypotheses

List 1-4 candidate causes. Use the failure pattern table in
`references/rhosp.md` (or `references/rhoso.md`) to map the first error
message to candidates (for example `No valid host`: project quota exceeded
(usually rejected at nova-api with 403 `Quota exceeded`, not NoValidHost;
rule it out first), compute service down or disabled, placement, server
group policy, scheduler filters). Prefer the candidate that explains the
first error, not a later side effect.

## 4. Evidence

For each hypothesis run only the checks that can confirm or rule it out:

```bash
ostack info quota <project-id>
ostack info hypervisor
ostack info port <port-id>
ostack info volume <volume-id>
ostack cp-health
ostack node <node> df
ostack node <node> free
ostack node <node> uptime
ostack os resource provider usage show <id>
ostack os resource provider inventory list <id>
ostack os server group show <id>
ostack os volume service list
```

Prefer the `info`, `events` and `logs` commands; `ostack os` (only `list` and `show`) adds
placement, server group, aggregate and volume service status. A `403: policy denies ...` line is a
gap (Unknown), not evidence. If a command is refused or denied (permission, policy, 403), never
suggest changing permissions, policy, the allowlist or settings, nor admin credentials; offer the
matching `ostack` command, or ask the operator to run the command themselves and paste the output.
A 403 is final whatever role the credential has (also admin): report the line as is, as a gap.
Mark each hypothesis `confirmed`, `ruled out` or `not proven` by the exact deciding line(s):

- Every claim cites an `ostack` output line, quoted as printed.
- A hypothesis without a supporting line stays `not proven`, never `confirmed`.
- An empty result (`(no matching log lines)`) is not proof of absence:
  wrong window, rotated log, other node, other request ID. With `--req-id`
  always pass `--since`; "in the last 1h" means older logs were not searched.
- All controllers must be in the config.yaml `nodes` inventory with role
  `controller`: nova-scheduler, nova-conductor and placement-api can handle
  a request on any controller, so an empty log on one controller is not
  evidence. With an incomplete inventory (fewer controllers than pacemaker
  nodes in `ostack cp-health`), "no matching lines" is Unknown, never
  `ruled out`; list the missing controllers under Unknowns.
- Stale request IDs: nova-api version discovery lines (`OPTIONS /`,
  `GET /`) can carry an earlier request ID. Ignore those that do not match
  the action or time of the request; never cite them as evidence.
- Gaps are unknowns, not evidence: `error: <node>: ...` (node not
  searched), `... N earlier lines omitted`, `[withheld: ...]`, `(+N more)`,
  `output truncated`, `overall: UNKNOWN`. A `***` is a redacted secret;
  never try to recover it.

## 5. Conclusion

Write a short answer (it is read during an incident) with the template in
[report-template.md](report-template.md), keeping its headings in order.

- Root cause: one or two sentences, only from `confirmed` hypotheses. If
  none is confirmed, say "root cause not proven" and give the most likely
  candidate as a hypothesis.
- Unknowns: list every gap from step 4.
- Operator actions: concrete next steps for the operator, each marked as
  fix, mitigation or further check. The agent performs none of them.

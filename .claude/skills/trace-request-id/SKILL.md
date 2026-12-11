---
name: trace-request-id
description: >-
  Trace one OpenStack request ID (req-<uuid>) across services (RHOSP 17.1:
  nova-api, nova-conductor, nova-scheduler, placement, nova-compute, then
  neutron, cinder, glance or keystone) with the read-only ostack CLI and build
  a UTC timeline with the first error. Use when the operator gives a req-...
  ID, or asks why one action on a server (boot, resize, migrate, attach,
  delete, ...) failed or what happened to it. Not for control plane health or
  general information questions.
---

# trace-request-id

Follow one request through the service logs, oldest line first, and find where it first went
wrong. This agent is strictly read-only: never suggest that you will retry, reset, delete or
change anything; such actions are the operator's own decision. Only run the `ostack` commands
shown here. Never ssh to nodes or call any other command line client. If a command is refused or
denied (permission, policy, 403), never suggest changing permissions, policy, the allowlist or
settings, nor admin credentials; offer the matching `ostack` command, or ask the operator to run
the command themselves and paste the output. A 403 is final whatever role the credential has (also
admin): report the line as is, as a gap.

## 1. Get the request ID

If the operator gave one, use it. Otherwise list the server actions:

```bash
ostack events server <server>
```

Rows are oldest first. Pick the action the operator asks about, else the
newest one whose `message` shows a failure (for example `Error`); note its
`request_id` and `start_time`. A missing `request_id` means it cannot be
traced through the logs; say so.

The ID must be exactly `req-<uuid>` (`req-` plus 8-4-4-4-12 hex digits). If
it does not match (truncated, wildcard, a server UUID, extra text), do not
guess: ask the operator for the full ID.

## 2. Pick the time window

`--since` counts back from now, as `<n>s`, `<n>m`, `<n>h` or `<n>d`, at most
`30d`. Always pass a `--since` that covers `start_time` with some margin (5
hours ago: `--since 6h`; 2 days ago: `--since 3d`); the default is only `1h`.
Actions older than 30 days cannot be traced; say so.

Each service's current log file and its last plain rotation (`<file>.1`)
are searched; compressed rotations (`.gz`) and older ones are not. Lines
older than the second-to-last rotation cannot be found, whatever `--since`
is. For an old action (days), an empty result means "not found in the
current or previous log", not "did not happen".

## 3. Search service by service

Follow the path of the request. Start at the API, then go downstream:

```bash
ostack logs nova-api --req-id <req-id> --since <window>
ostack logs nova-conductor --req-id <req-id> --since <window>
ostack logs nova-scheduler --req-id <req-id> --since <window>
ostack logs placement-api --req-id <req-id> --since <window>
ostack logs nova-compute --req-id <req-id> --since <window> --node <node>
```

Use `--node <node>` once a line shows the node (for `nova-compute`, the
server's compute host). Search other services only when a message points there:

```bash
ostack logs <service> --req-id <req-id> --since <window>
```

- `neutron-server`: ports, VIF plugging, `vif_plugging_timeout`, network errors.
- `cinder-api`, `cinder-scheduler`, `cinder-volume`: volume attach, detach,
  boot from volume.
- `glance-api`: image download or image not found.
- `keystone`: authentication or authorization (401, 403) errors.

Every log service: `nova-api`, `nova-conductor`, `nova-scheduler`, `placement-api`,
`nova-compute`, `neutron-server`, `keystone`, `glance-api`, `cinder-api`,
`cinder-scheduler`, `cinder-volume`, `ovn-metadata-agent` (computes; oslo.log, may be traced).
Only `libvirt` and `ovn-controller` have no request ids: never with `--req-id`, only `--since` and `--node`.

## 4. Read the output

Each line is `timestamp | node | service | level | message`, UTC, oldest
first (all timestamps are UTC once `log_timezone` in config.yaml matches the
node clock zone), for example:

```text
2026-01-01T10:00:01Z | controller-0 | nova-api | INFO | POST /v2.1/servers ...
2026-01-01T10:00:09Z | compute-0 | nova-compute | ERROR | Instance failed to spawn ...
skipped (no log): controller-1
error: controller-2: ssh failed
```

- `... N earlier lines omitted`: the start of the request is hidden. Narrow
  `--since` or add `--node` first; `--json` only as a last resort (up to 2000
  matching lines per node).
- `(no matching log lines)`: nothing matched in that window. `(no matching
  log lines in the last 1h; ...)`: `--since` was left out; not searched older.
- `skipped (no log): ...`: the service does not run there; not an error.
- `error: <node>: ...` (RHOSO: a pod): that node or pod could not be searched;
  this part of the picture is missing. Say so.
- `[withheld: ...]`: the rest of the line was held back (escape or control
  characters near a possible secret). The content is unknown.
- `***`: a redacted secret. Never try to recover it.
- Exit 1 with `ostack: all nodes failed` (RHOSO: `all pods failed`) on stderr:
  nothing could be searched. Report the `error:` lines; unknown, not empty.

An empty result is not proof that the request never reached a service: wrong
window, older or compressed rotated file (not searched), node missing from
the inventory, or another request ID (see below).

## 5. Limits

- RHOSO (`platform: rhoso`): never pass `--node` (except `nova-compute`, EDPM
  nodes only); pod name in the node column; `cinder-volume` is not available,
  other EDPM logs are Unknown. See `openstack-rca/references/rhoso.md`.
- No pacemaker, galera or rabbitmq logs: use the `check-control-plane` skill.
- Request IDs can differ between services: nova calls neutron, cinder and
  glance with their own request IDs. `--req-id` matches any request ID in
  the log line's context, so a downstream line is found only when the
  service logs the global request ID too. Never write "no logs in
  neutron-server" (or another downstream service) without this caveat.
- Only one service per search; `--req-id` needs the full ID.
- Stale request IDs: nova-api can log an earlier (stale) request ID on a
  later version discovery line (`OPTIONS /`, `GET /`), so `--req-id` can
  return unrelated lines. Ignore `OPTIONS /` and `GET /` lines that do not
  match the action or time of the request; never use them as evidence.
- All controllers must be in the config.yaml `nodes` inventory with role
  `controller`: nova-scheduler, nova-conductor and placement-api can handle
  a request on any controller, so an empty log on one controller is not
  evidence. With an incomplete inventory (fewer controllers than pacemaker
  nodes in `ostack cp-health`), "no matching lines" is Unknown, not ruled out.

## 6. Build the timeline and answer

Merge the lines of all services, sort by timestamp (UTC), drop repeats and
mark the first `ERROR` and the first `WARNING`. Then answer with:

1. Summary: what the request was, the outcome, the likely failing service.
2. Short timeline (5-15 lines): `timestamp | node | service | level | message`,
   with the first error marked.
3. First failure point: service, node, and the message quoted.
4. What is unknown: failed nodes, omitted lines, withheld lines, services
   not searched, downstream request IDs not found.
5. Suggested operator actions, if any, marked as hypotheses when the logs
   do not prove them and clearly labelled as for the operator to perform
   (this agent changes nothing).

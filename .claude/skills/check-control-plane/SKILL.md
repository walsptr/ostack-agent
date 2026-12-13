---
name: check-control-plane
description: >-
  Check OpenStack control plane health (RHOSP 17.1: pacemaker cluster, key
  bundles such as galera, rabbitmq, haproxy, redis and ovn-dbs, and the
  containers on each controller; RHOSO 18: status of the control plane and
  data plane custom resources) with the read-only ostack CLI. Use when the
  operator asks whether the control plane or controllers are healthy, about
  pacemaker, quorum, galera or rabbitmq status, or as the first step when many
  API calls fail at once.
---

# check-control-plane

Run `ostack cp-health`, interpret the verdict and the key lines, then do read-only follow-up
checks. This agent is strictly read-only: never suggest that you will restart, clean up, enable or
fence anything. Recommend such actions to the operator only as their own decision, clearly marked.
Only run the `ostack` commands shown here. Never ssh to nodes or call any other command line
client. If a command is refused or denied (permission, policy, 403), never suggest changing
permissions, policy, the allowlist or settings, nor admin credentials; offer the matching `ostack`
command, or ask the operator to run the command themselves and paste the output. A 403 is final
whatever role the credential has (also admin): report the line as is, as a gap.

## 1. Run the check

`ostack cp-health`, or for one controller only (cluster-wide pacemaker view plus that node's
containers; no controller count check; RHOSP only) `ostack cp-health --node <node>`.
Add `--json` only if a list ends with `(+N more)` or `... N more`: JSON shows more items, with an
`omitted` count.

## 2. Read the verdict (first line)

- `overall: OK` - only when everything was read completely and is healthy: pacemaker quorum, the
  required bundles (galera, rabbitmq, haproxy) present, every bundle shown healthy, no stopped
  resource, no failed action or fencing problem, no maintenance mode, every configured controller
  online and every checked controller's containers healthy, and no check failed.
- `overall: DEGRADED` - at least one problem was found, or a check failed, or the output was
  truncated. Name every problem line you see.
- `overall: UNKNOWN` - not enough data: no usable pacemaker view, shown as `pacemaker: unavailable`
  or `pacemaker (from <node>): unrecognized output`. Never conclude "healthy" from UNKNOWN. Say
  the state is unknown and report the `error:` lines that explain why (ssh, wrapper, sudoers).

Exit code 1 happens in two ways:
- No `overall:` line, stderr shows `ostack: all nodes failed` and `error: <node>: ...` lines
  (RHOSO: one per CR kind): every check failed.
- `overall: UNKNOWN` with `error:` lines and no `containers` line (RHOSO: no CR line): nothing
  usable was read. Report it as unknown.

A config error (no controllers configured, unknown node) is one `ostack:` line on stderr; pass it
on as is.

RHOSO 18 (`platform: rhoso`): the verdict comes from the status of the OpenStackControlPlane and
OpenStackDataPlaneNodeSet custom resources (CRs), not pacemaker or containers. One line per CR,
`controlplane|nodeset <name> | ready: yes|no|? | version: ... | deployed: ...`
(`| stale`: the operator has not processed the latest change yet), then
`condition: <type>=<status> <reason>: <message>` per condition not True. OK needs every CR of both
kinds Ready, current and deployed, with no `error:` line; any `ready: no` or `deployed: no` is
DEGRADED; a missing kind, an empty list (`none found`), `output not recognized` or `stale` is
UNKNOWN. The `node` and `logs` follow-ups below are RHOSP only.

## 3. Key lines

- `pacemaker (from <node>): quorum yes|no | dc <node> | maintenance yes|no`: `quorum no` means the
  cluster cannot run resources safely (split or stopped cluster). `maintenance yes` means
  pacemaker is not managing resources; health of resources is then not guaranteed.
- `nodes: online ... | offline ... | standby ... | other ...`: any node outside `online` is a
  problem. `node-?` is a node name that could not be shown.
- `controllers: M online < N configured`: fewer pacemaker nodes online than controllers in
  `config.yaml`. A controller is down or not in the cluster.
- `<bundle>: H/T healthy | unhealthy: ...` first for the required bundles `galera-bundle`,
  `rabbitmq-bundle`, `haproxy-bundle`, then the optional `redis-bundle`, `ovn-dbs-bundle` (only
  when present), then other bundles: galera = database, rabbitmq = RPC messaging, haproxy = API
  load balancer, redis = cache/coordination, ovn-dbs = OVN northbound/southbound DB.
  `missing bundles:` lists required bundles not found at all. An absent optional bundle is normal
  on RHOSP 17.1 (redis is optional, OVN DBs may run outside pacemaker) and is never shown as
  missing; a present one that is unhealthy or has no instance still makes the verdict DEGRADED.
- `bundles: N more not shown (M unhealthy)`: hidden bundles; M > 0 is bad.
- `stopped:` stopped/unmanaged resources, incl. `<clone> stopped on N node(s)`.
- `failed actions:` failed resource operations (monitor, start, stop) with node and reason;
  usually the best pointer to the broken service.
- `fencing:` failed fencing actions; items prefixed `pending: ` are in progress. A node may have
  been or may be about to be power-cycled.
- `containers <node>: running R/T | unhealthy ... | exited ... | starting ...`: `unhealthy` =
  failing container health check, `exited` = stopped with a non-zero code, `starting` = still in
  its first health check (re-check later before drawing conclusions), `other ...` = any other
  container state (created, paused, ...), `malformed N` = N lines of the container list could not
  be parsed, `no containers` = nothing listed. Each of these blocks OK.
- `leftover a,b` (containers line): pacemaker bundle replica containers (`Created` or
  `Exited (0)`) not running on this node, a normal pacemaker bundle artifact (which node runs the
  replica is not checked). Leftovers of a bundle shown healthy (replica index below T), or of an
  optional redis/ovn-dbs bundle that is not configured, never decide the verdict: they are
  informational. A leftover only blocks OK when its bundle is unhealthy, missing or unknown, its
  replica index is not below T, or the leftover list is cut; the cause is then that bundle line,
  `missing bundles:` or `output truncated`, and the `leftover` line only when no such line is
  shown. Never name a
  leftover as the cause of DEGRADED when any other problem line is shown (`stopped:`,
  `failed actions:`, `fencing:`, an `unhealthy` bundle, `missing bundles:`, `nodes:`
  offline/standby, `controllers: M online < N configured`, `quorum no`, `maintenance yes`,
  `error:`, `output truncated`, container `unhealthy`/`exited`/`starting`/`other`/`malformed`).
  Never suggest to clean up, remove or restart leftover containers, not even as an operator
  action, unless the line of their own bundle is unhealthy.
- `output truncated`: the source output was cut; the verdict cannot be OK and something may be
  hidden. Say so.
- `error: <node>: <check>: <reason>`: a check could not run on that node (ssh failure, wrapper
  rejection, missing sudoers rule). That part of the picture is missing.

Instance HA: `compute-unfence-trigger-clone` runs only on compute nodes, so it is Stopped on
controllers by design and `ostack cp-health` ignores its `Stopped: [ ... ]` list when every node
in it is a controller (a full cluster node in the pacemaker `Online` list). If it still shows under
`stopped:`, it is stopped on a compute (remote) or unknown/offline node, is disabled, or has
failed: a real problem, since unfencing of that compute node may have failed.

## 4. Read-only follow-up

Pick only what the findings point to:

```bash
ostack info service
ostack info agent
ostack node <node> df
ostack node <node> free
ostack node <node> uptime
ostack logs <service> --since 1h
ostack logs <service> --since 30m --node <node>
ostack os catalog list
```

A `stopped: ip-<address>` VIP: map it to services as in the openstack-rca rhosp reference (Hints).

- Compute services down or network agents not alive: the API view of the same problem; list the
  affected hosts.
- Full disk (`df`) is a common cause of galera and rabbitmq failures; low memory (`free`) or a
  recent reboot (`uptime`) explain restarts.
- `logs` services: `nova-api`, `nova-conductor`, `nova-scheduler`, `placement-api`,
  `neutron-server`, `keystone`, `glance-api`, `cinder-api`, `cinder-scheduler`,
  `cinder-volume`; on computes `nova-compute`, `libvirt`, `ovn-controller`,
  `ovn-metadata-agent`. No pacemaker or galera/rabbitmq logs through `ostack`.

## 5. Answer

1. Verdict line, quoted, then the exact lines that decide the verdict (for example
   `stopped: ip-192.0.2.10`), quoted before any informational line. Call a shown `leftover` line
   informational unless it is the only reason (see section 3).
2. Problems, most severe first (quorum, offline controllers, fencing, key bundles, failed actions,
   containers), each with the line it came from.
3. What is unknown (errors, truncation).
4. Follow-up results and a short likely-cause statement, marked as a hypothesis when the data does
   not prove it.
5. Suggested operator actions, if any, clearly labelled as for the operator to perform (this agent
   changes nothing).

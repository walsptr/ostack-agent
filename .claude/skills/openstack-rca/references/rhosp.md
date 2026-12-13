# RCA reference: RHOSP 17.1

RHOSP 17.1 (director/TripleO, Wallaby): services run in podman containers,
logs are under `/var/log/containers/` on each node, and the controllers form
a pacemaker cluster. The agent reads them only through `ostack`.

## Node roles

- Controller (usually 3): API services, schedulers, conductors, placement,
  neutron server, keystone, glance, cinder, plus the pacemaker cluster with
  galera, rabbitmq and haproxy, and on some deployments redis and the OVN
  databases.
- Compute: `nova-compute`, libvirt and the OVN controller / metadata agent.
  The compute host of a server is in `ostack info server <server>`.

## Log services

`ostack logs <service>` knows these services:

| Service | Runs on | Look here for |
| --- | --- | --- |
| `nova-api` | controllers | API request accepted or rejected, quota errors |
| `nova-conductor` | controllers | build/retry decisions, `No valid host`, DB errors |
| `nova-scheduler` | controllers | filter results, why no host was chosen |
| `placement-api` | controllers | allocation candidates, inventory, resource provider |
| `nova-compute` | computes | spawn, VIF plugging, volume attach, libvirt errors |
| `neutron-server` | controllers | ports, port binding failures, network-vif-plugged events |
| `keystone` | controllers | authentication and authorization (401, 403) |
| `glance-api` | controllers | image not found, image download |
| `cinder-api` | controllers | volume API requests, attach/detach requests |
| `cinder-scheduler` | controllers | no valid backend, capacity |
| `cinder-volume` | controllers | backend driver errors, connection info |
| `libvirt` | computes | `virtqemud`: qemu start/stop, `qemu unexpectedly closed the monitor` |
| `ovn-controller` | computes | OVN port binding (`Claiming lport`), southbound DB connection |
| `ovn-metadata-agent` | computes | instance metadata proxy errors |

`libvirt` and `ovn-controller` logs have no request ids: read them with
`--since` (and `--node` = the compute host), never with `--req-id`.
`ovn-metadata-agent` logs through oslo.log, so `--req-id` works for it.
On a node without `libvirt/` or `openvswitch/` (a controller, or a node
installed before those log ACLs were added) they answer "log not
available": that is Unknown, not ruled out and not evidence.

Log messages are shown up to 1000 characters; a longer one keeps its head
and tail around ` ... `, so the end of a long line (scheduler
`required_traits=...`, placement `status: 400`) is still there. Text cut out
of the middle was not seen: do not conclude it was absent.

Not available through `ostack`: pacemaker, galera, rabbitmq, haproxy, OVN
DB, per-instance qemu and system journal logs. Use `ostack cp-health` for the cluster.

## Pacemaker bundles

`ostack cp-health` reports these key bundles (required ones are listed
under `missing bundles:` when absent; optional ones are reported and judged
only when present, because RHOSP 17.1 may run without them):

| Bundle | Required | Role | Typical symptom when unhealthy |
| --- | --- | --- | --- |
| `galera-bundle` | yes | MariaDB/Galera database | `DBConnectionError`, `OperationalError`, API 500 everywhere |
| `rabbitmq-bundle` | yes | RPC messaging | `MessagingTimeout`, `AMQP server ... unreachable`, actions stuck |
| `haproxy-bundle` | yes | API load balancer and VIPs | API endpoints unreachable, 503 |
| `redis-bundle` | optional | cache / coordination | slow or failing coordination, token cache problems |
| `ovn-dbs-bundle` | optional | OVN northbound/southbound DB | ports not bound, network-vif-plugged timeouts, no connectivity |

Without `ovn-dbs-bundle` the OVN databases run outside pacemaker; their
health is then not part of `cp-health` (use `ostack info agent` and
`neutron-server` logs).

Also check `quorum`, offline controllers, `failed actions:` and `fencing:`
lines (see the `check-control-plane` skill).

A `leftover` item in a `containers` line (a bundle replica container
`Created` or `Exited (0)` not running on that node) is a normal pacemaker
bundle artifact. Leftovers of a healthy bundle, or of an optional bundle
that is not configured, never decide the verdict: they are informational.
Never name a leftover as the cause of DEGRADED when another problem line is
shown (for example `stopped:`, `failed actions:` or an unhealthy bundle),
and never suggest to clean up, remove or restart leftover containers, not
even as an operator action, unless their own bundle line is unhealthy. See
the `check-control-plane` skill.

## Failure patterns

Map the first error message to hypotheses, then prove or rule them out with
the commands listed (read-only).

| First error / symptom | Hypotheses | Prove with |
| --- | --- | --- |
| `No valid host` (server in ERROR after boot, resize or migrate) | project quota exceeded (usually rejected at nova-api with 403 `Quota exceeded`, not NoValidHost; rule it out first) | `ostack info quota <project-id>`, `ostack logs nova-api --since <window>` |
| | compute service down or disabled | `ostack info service`, `ostack info hypervisor` |
| | placement has no candidates (inventory, allocation ratio, traits) | `ostack logs placement-api --since <window>`, `ostack os resource provider usage show <id>` (used), `ostack os resource provider inventory list <id>` (total, reserved, allocation ratio), `ostack os resource provider trait list <id>` (traits the flavor requires) |
| | server group policy (anti-affinity or affinity) cannot be satisfied | `ostack os server group show <id>` (policy and members; IDs from `ostack os server group list --long`), `ostack logs nova-scheduler --since <window>` |
| | scheduler filters removed every host | `ostack logs nova-scheduler --since <window>`, `ostack logs nova-conductor --since <window>` |
| | flavor extra specs no host can satisfy (`trait:*=required`, `aggregate_instance_extra_specs:*`, `resources:*`, `hw:*`) | `ostack info flavor <flavor-id>` (flavor from `ostack info server <id>`), `ostack os aggregate show <id>` (hosts and metadata; IDs from `ostack os aggregate list`) |
| `VirtualInterfaceCreateException` or `Timeout waiting for ... network-vif-plugged` (`vif_plugging_timeout`) | network agent or OVN controller down | `ostack info agent` |
| | spawn timed out waiting for network-vif-plugged | `ostack logs nova-compute --since <window> --node <node>` |
| | port not bound (`binding_vif_type` is `binding_failed` or `unbound`) | `ostack info port <port-id>` |
| | neutron server or OVN DB slow or failing | `ostack logs neutron-server --since <window>`, `ostack cp-health` (`ovn-dbs-bundle`) |
| | OVN controller on the compute did not claim the port or lost its southbound DB connection | `ostack logs ovn-controller --since <window> --node <node>` (a missing `Claiming lport <port-id>` line counts only under the conditions in Hints) |
| | instance boots but gets no metadata (no SSH key, cloud-init fails) | `ostack logs ovn-metadata-agent --since <window> --node <node>` |
| `Instance failed to spawn`, `libvirtError` or `qemu unexpectedly closed the monitor` (server in ERROR after boot) | spawn error seen by nova-compute (first error and its time) | `ostack logs nova-compute --req-id <req-id> --since <window> --node <node>` |
| | qemu or libvirt could not start the guest (CPU model, machine type, memory, disk or device) | `ostack logs libvirt --since <window> --node <node>` (`--since` reaching back past the nova-compute error time) |
| | compute node out of memory or disk | `ostack node <node> free`, `ostack node <node> df` |
| `MessagingTimeout`, `AMQP server ... unreachable` | rabbitmq unhealthy or partitioned | `ostack cp-health` (`rabbitmq-bundle`) |
| | controller overloaded or disk full | `ostack node <node> free`, `ostack node <node> df` |
| `DBConnectionError`, `OperationalError`, `Lost connection to MySQL server` | galera unhealthy or not synced | `ostack cp-health` (`galera-bundle`) |
| | disk full on a controller | `ostack node <node> df` |
| Volume attach or detach failed, volume stuck in `attaching` or `error` | volume state or attachment wrong | `ostack info volume <volume-id>` |
| | cinder backend or scheduler error | `ostack logs cinder-volume --since <window>`, `ostack logs cinder-scheduler --since <window>`, `ostack logs cinder-api --since <window>`, `ostack os volume service list` (a `cinder-volume` backend `down` or `disabled`) |
| | compute side connection error | `ostack logs nova-compute --since <window> --node <node>` |
| Node full (`No space left on device`, services restarting) | filesystem full | `ostack node <node> df` |
| | memory pressure or recent reboot | `ostack node <node> free`, `ostack node <node> uptime` |
| 401 / 403 on every call | keystone or token problem | `ostack logs keystone --since <window>`, `ostack cp-health` |
| Image not found or download failed | glance or backend error | `ostack logs glance-api --since <window>` |
| Many APIs fail at once, 503 | haproxy, galera or rabbitmq down, quorum lost | `ostack cp-health` |
| `stopped: ip-<address>` in `cp-health` (a pacemaker VIP is down) | the API endpoints on that VIP are unreachable | `ostack os catalog list` (endpoint URLs of every service), `ostack os endpoint list` (the same with region; may answer 403, see Hints) |

## Hints

- Follow the request path: `nova-api` -> `nova-conductor` ->
  `nova-scheduler` -> `placement-api` -> `nova-compute` -> `neutron-server`
  / `cinder-volume` / `glance-api`. The first service with an error is
  usually closest to the cause; later errors are often side effects.
- `No valid host` is logged by `nova-conductor`; the reason is usually in
  `nova-scheduler` (filters) or `placement-api` (no candidates) lines at the
  same time.
- The placement resource provider UUID of a compute node is its hypervisor
  ID from `ostack info hypervisor` (Nova microversion 2.53 or later); or
  find it by name with `ostack os resource provider list`.
- `ostack os` runs only `list` and `show`. A `403: policy denies ...` line
  is a gap (Unknown), not evidence, whatever role the credential has (the
  cloud policy denies it, final); never suggest admin or other credentials.
- Downstream services may log their own request IDs; an empty
  `--req-id` search there is not proof the request never arrived.
- nova-api `OPTIONS /` and `GET /` (version discovery) lines can carry a
  stale request ID from an earlier request on the same worker, so a
  `--req-id` search can return them although they are unrelated. Skip them
  when they do not match the action or time; they are never evidence.
- Every controller (usually 3) must be in the config.yaml `nodes` inventory
  with role `controller`: nova-scheduler, nova-conductor and placement-api
  may handle a request on any of them. An empty result with controllers
  missing from the inventory is Unknown, not ruled out.
- For `nova-compute`, `libvirt`, `ovn-controller` and `ovn-metadata-agent`,
  `<node>` is the compute host from `ostack info server <server>`; always
  pass `--node`, without it every node in the inventory is asked.
- `libvirt` and `ovn-controller` lines have no request id: correlate them
  only by time, `--node` and the message. Any other line is context, not
  evidence of the cause.
- A `libvirt` line is evidence when it has the same `--node` and time
  (within one minute) as the `nova-compute` error and carries the instance
  UUID or the same error text (`libvirtError`, `qemu unexpectedly closed
  the monitor` or the qemu message that nova-compute quotes;
  `virtqemud.log` often names the domain `instance-...`, not the UUID).
- An `ovn-controller` line is evidence when it is on the same `--node`,
  between the boot/spawn start time and the `nova-compute` error time, and
  carries the port UUID (`Claiming lport <port-id>`) or reports a lost
  southbound DB connection. Not the one-minute rule: nova-compute logs the
  VIF timeout only `vif_plugging_timeout` (default 300 s) after spawn
  started, while the port claim happens at boot/spawn time.
- `--since` only reaches back from now: pick one that reaches past the
  error (or boot) time, e.g. `--since 3h` for an error 2 hours ago. Text
  output keeps the newest 39 lines; after a `... N earlier lines omitted`
  line the error time may be cut off: run it again with `--json` (every
  record the node returned: at most the last 5000 lines of the current log
  file and its last plain rotation) or a narrower `--since` that still
  covers the error time (fewer lines).
- No `Claiming lport <port-id>` line is evidence that OVN controller did
  not claim the port only when the log answered (not `log not available`),
  `--since` covers the boot/spawn time, the output is not cut (no
  `earlier lines omitted` line) and the oldest record returned is at or
  before the boot/spawn time (the node reads only the last 5000 lines of
  the current log file and its last plain rotation, so a busy log or one
  rotated more than once may not reach back that far without any
  marker); otherwise the port claim is Unknown.
- A compute service `down` together with a `nova-compute` log that stopped
  points to the compute node itself: check `ostack node <node> uptime`.
- Instance HA: `compute-unfence-trigger-clone` is stopped on controllers by
  design and `cp-health` ignores that. If it still shows under `stopped:`,
  it is stopped on a compute node (or disabled/failed): unfencing of that
  compute may have failed, a real lead for instances not recovering after a
  compute failure.
- A VIP is the pacemaker resource `ip-<address>`. To name the services
  behind a stopped VIP, run `ostack os catalog list` (the catalog of the
  token, no extra API read; `--json` for region and endpoint IDs) and look
  for endpoint URLs with that address, then `ostack os endpoint list` for
  the same with region and interface; a 403 there is a gap, not evidence.
  When the URLs carry host names instead of addresses, the match is
  Unknown unless the operator confirms which name resolves to the VIP. A
  VIP on no endpoint URL may serve the OVN DBs, redis or a network without
  API endpoints: say so, do not guess a service. Report the affected
  services; bringing the VIP back is the operator's decision.

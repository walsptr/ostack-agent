# RCA reference: RHOSO 18

RHOSO 18 (Red Hat OpenStack Services on OpenShift): the control plane runs
as pods in the openstack namespace, managed by operators through the
`OpenStackControlPlane` custom resource (CR); computes are EDPM data plane
nodes grouped in `OpenStackDataPlaneNodeSet` CRs. The agent reads them only
through `ostack` (pod logs and CR status, never a shell in a pod; EDPM
nodes over ssh through the node wrapper, as on RHOSP).

Not verified in a lab: the pod selectors and container names behind
`ostack logs <service>`, the CR condition names and the failure patterns below come
from the upstream operators and have not been checked on a real RHOSO
cloud. Treat a surprising result (no pods, `skipped (no log)` everywhere,
an empty condition list) as a possible tool gap, not as cloud evidence.

## What cannot be read yet

- EDPM data plane logs other than `nova-compute` (libvirt, OVN controller,
  metadata agent) are not available. That part of the compute side (spawn,
  VIF plugging, volume connection) is Unknown, never ruled out.
- `--node` is not supported for the control plane pod services:
  `ostack logs <service>` (any service except `nova-compute`) and
  `ostack cp-health` exit 1 with `--node is not supported for rhoso`.
- `cinder-volume`, galera, rabbitmq, OVN database and OpenShift node logs
  are not available through `ostack`.

## Log services

`ostack logs <service>` knows these services on rhoso (control plane pods):

| Service | Look here for |
| --- | --- |
| `nova-api` | API request accepted or rejected, quota errors |
| `nova-conductor` | build/retry decisions, `No valid host`, DB errors (cell0 and cell1 conductors) |
| `nova-scheduler` | filter results, why no host was chosen |
| `placement-api` | allocation candidates, inventory, resource provider |
| `neutron-server` | ports, port binding failures, network-vif-plugged events |
| `keystone` | authentication and authorization (401, 403) |
| `glance-api` | image not found, image download |
| `cinder-api` | volume API requests, attach/detach requests |
| `cinder-scheduler` | no valid backend, capacity |

Reading the output:

- The node column is the **pod name** (for example `nova-api-0`), not a
  host. Every pod of the service is read; no inventory is needed.
- Only the current container log of each pod is read (newest 2000 lines,
  within `--since`). Lines from before a container restart and from
  deleted pods are not seen: an empty result is "not found in the current
  pod logs", not "did not happen".
- `skipped (no log): <pod>`: the pod has none of the service's log
  containers; not an error, but if every pod is skipped the selectors may
  be wrong (see "Not verified in a lab").
- `error: <pod>: ...` (for example an oc logs failure): that pod could not be read; its part
  of the picture is missing. `error: N more pods failed`: more failed pods
  than shown.
- `error: pods: N more pods not read (limit 16)`: at most 16 pods are read;
  the rest were not searched, so an empty result is Unknown.
- Exit 1 with `ostack: all pods failed` on stderr: no pod could be read.
  The result is unknown, not empty.
- Request IDs differ between services exactly as on RHOSP: an empty
  `--req-id` search in a downstream service is not proof the request never
  arrived.

## EDPM nodes

On rhoso, node checks (`ostack node <edpm-node> df`, also `free` and
`uptime`) and `nova-compute` logs (`ostack logs nova-compute --node <edpm-node>`,
`--node` optional) work **only** on config nodes with the role `edpm` (exact,
case-sensitive), over ssh through the same node wrapper as on RHOSP;
OpenShift and control plane nodes are never contacted. EDPM log services
(over ssh, never pods):

| Service | Look here for |
| --- | --- |
| `nova-compute` | spawn, VIF plugging, volume connection, libvirt errors seen by nova |

- Without `--node` every EDPM node is read. The node column is the config
  **node name**, as on RHOSP, and failures say `nodes`, not `pods`:
  `error: N more nodes failed`, and exit 1 with `ostack: all nodes failed`.
- A node without the role `edpm` exits 1 before any ssh:
  `ostack: ostack node: node is not an EDPM node (role 'edpm') for rhoso`
  (node checks) or
  `ostack: ostack logs: node is not an EDPM node (role 'edpm') for rhoso`
  (logs).
- No node with the role `edpm`: `ostack logs nova-compute` exits 1 with
  `ostack: no EDPM nodes configured (role 'edpm'); add them to config.yaml`.
- `nova-compute` with no `edpm` node in the inventory, or with the failing
  compute host missing from it, is Unknown, not ruled out.

## Control plane health

`ostack cp-health` reads the status of the `OpenStackControlPlane` and
`OpenStackDataPlaneNodeSet` CRs (no pacemaker on RHOSO). One line per CR:
`controlplane|nodeset <name> | ready: yes|no|? | version: ... | deployed: ...`,
then up to 3 `condition: <type>=<status> <reason>: <message>` lines for
conditions that are not True.

- `overall: OK`: both kinds read, every CR `Ready=True`, none `stale`, no
  `error:` line.
- `overall: DEGRADED`: some CR has `Ready=False` (`ready: no`) or a node set
  is not deployed (`deployed: no`). The `condition:` lines name the failing
  part (for example a condition about Nova, RabbitMQ or Galera on the
  control plane, or a deployment service on a node set).
- `overall: UNKNOWN`: a kind could not be read or recognized, a CR is
  `stale` (the operator has not processed the latest change), a CR has no
  `Ready` condition, or a list is empty (`nodeset: none found` or
  `controlplane: none found`). An empty node set list is UNKNOWN, never OK.

## Failure patterns

Map the first error message to hypotheses, then prove or rule them out with
the commands listed (read-only). `<window>` covers the incident time.

| First error / symptom | Hypotheses | Prove with |
| --- | --- | --- |
| `No valid host` (server in ERROR after boot, resize or migrate) | project quota exceeded (usually 403 `Quota exceeded` at nova-api; rule it out first) | `ostack info quota <project-id>`, `ostack logs nova-api --since <window>` |
| | compute service down or disabled, EDPM node not deployed | `ostack info service`, `ostack info hypervisor`, `ostack cp-health` |
| | compute host out of disk or memory | `ostack node <edpm-node> df`, `ostack node <edpm-node> free`, `ostack logs nova-compute --since <window>` |
| | placement has no candidates (inventory, allocation ratio, traits) | `ostack logs placement-api --since <window>`, `ostack os resource provider usage show <id>` (used), `ostack os resource provider inventory list <id>` (total, reserved, allocation ratio), `ostack os resource provider trait list <id>` (traits the flavor requires) |
| | server group policy (anti-affinity or affinity) cannot be satisfied | `ostack os server group show <id>` (policy and members; IDs from `ostack os server group list --long`), `ostack logs nova-scheduler --since <window>` |
| | scheduler filters removed every host | `ostack logs nova-scheduler --since <window>`, `ostack logs nova-conductor --since <window>` |
| | flavor extra specs no host can satisfy | `ostack info flavor <flavor-id>`, `ostack os aggregate show <id>` (hosts and metadata; IDs from `ostack os aggregate list`) |
| `VirtualInterfaceCreateException` or `vif_plugging_timeout` | network agent or OVN controller down | `ostack info agent` |
| | port not bound (`binding_failed` or `unbound`) | `ostack info port <port-id>`, `ostack logs neutron-server --since <window>` |
| | compute side (spawn, VIF plugging) | `ostack logs nova-compute --req-id <req-id> --since <window>`; libvirt and OVN controller logs are Unknown |
| `MessagingTimeout`, `AMQP server ... unreachable` | RabbitMQ not ready | `ostack cp-health` (control plane `condition:` lines), `ostack logs nova-conductor --since <window>` |
| `DBConnectionError`, `OperationalError` | Galera not ready | `ostack cp-health` (control plane `condition:` lines) |
| Volume attach or detach failed | volume state or attachment wrong | `ostack info volume <volume-id>` |
| | cinder API or scheduler error | `ostack logs cinder-api --since <window>`, `ostack logs cinder-scheduler --since <window>` |
| | cinder backend down or disabled | `ostack os volume service list` (`cinder-volume` state and status only; a service status is no substitute for its logs, so a backend error stays Unknown) |
| | backend or compute side connection error | `ostack logs nova-compute --req-id <req-id> --since <window>`; `cinder-volume` logs are Unknown |
| Node set not deployed (`deployed: no`) | EDPM deployment failed or still running | `ostack cp-health` (node set `condition:` lines), `ostack info service`, `ostack info hypervisor` |
| Compute service down (`ostack info service`) | EDPM node down, rebooted or out of disk | `ostack node <edpm-node> uptime`, `ostack node <edpm-node> df`, `ostack logs nova-compute --node <edpm-node> --since <window>` |
| CR `Ready=False` on the control plane | a service deployment not ready | `ostack cp-health`, then `ostack logs <service> --since <window>` for the service named in the condition |
| `stale` CR or `overall: UNKNOWN` | change not reconciled yet, or status not readable | `ostack cp-health`; report Unknown, do not conclude healthy |
| 401 / 403 on every call | keystone or token problem | `ostack logs keystone --since <window>`, `ostack cp-health` |
| Image not found or download failed | glance or backend error | `ostack logs glance-api --since <window>` |
| Many APIs fail at once, 503 | control plane not ready | `ostack cp-health` |

## Hints

- Follow the request path: `nova-api` -> `nova-conductor` ->
  `nova-scheduler` -> `placement-api` -> `nova-compute` (EDPM nodes) ->
  `neutron-server` / `cinder-api` / `glance-api`.
- The placement resource provider UUID of a compute node is its hypervisor
  ID from `ostack info hypervisor` (Nova microversion 2.53 or later); or
  find it by name with `ostack os resource provider list`.
- `ostack os` runs only `list` and `show`. A `403: policy denies ...` line
  is a gap (Unknown), not evidence, whatever role the credential has (the
  cloud policy denies it, final); never suggest admin or other credentials.
- nova-api `OPTIONS /` and `GET /` lines can carry a stale request ID, as on
  RHOSP; they are never evidence.
- When the evidence stops at the compute host, search `nova-compute` there
  (`--node` with its config name, role `edpm`). If it is not in the
  inventory, or the error is in libvirt or OVN controller, name the host
  from `ostack info server <server>` and list its logs under Unknowns.

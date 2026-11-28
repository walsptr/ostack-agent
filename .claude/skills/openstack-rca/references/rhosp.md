# RCA reference: RHOSP 17.1

RHOSP 17.1 (director/TripleO, Wallaby): services run in podman containers,
logs are under `/var/log/containers/` on each node, and the controllers form
a pacemaker cluster. The agent reads them only through `ostack`.

## Node roles

- Controller (usually 3): API services, schedulers, conductors, placement,
  neutron server, keystone, glance, cinder, plus the pacemaker cluster with
  galera, rabbitmq, redis, haproxy and the OVN databases.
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

Not available through `ostack`: pacemaker, galera, rabbitmq, haproxy, OVN,
libvirt and system journal logs. Use `ostack cp-health` for the cluster.

## Pacemaker bundles

`ostack cp-health` reports these key bundles:

| Bundle | Role | Typical symptom when unhealthy |
| --- | --- | --- |
| `galera-bundle` | MariaDB/Galera database | `DBConnectionError`, `OperationalError`, API 500 everywhere |
| `rabbitmq-bundle` | RPC messaging | `MessagingTimeout`, `AMQP server ... unreachable`, actions stuck |
| `redis-bundle` | cache / coordination | slow or failing coordination, token cache problems |
| `haproxy-bundle` | API load balancer and VIPs | API endpoints unreachable, 503 |
| `ovn-dbs-bundle` | OVN northbound/southbound DB | ports not bound, network-vif-plugged timeouts, no connectivity |

Also check `quorum`, offline controllers, `failed actions:` and `fencing:`
lines (see the `check-control-plane` skill).

## Failure patterns

Map the first error message to hypotheses, then prove or rule them out with
the commands listed (read-only).

| First error / symptom | Hypotheses | Prove with |
| --- | --- | --- |
| `No valid host` (server in ERROR after boot, resize or migrate) | project quota exceeded (usually rejected at nova-api with 403 `Quota exceeded`, not NoValidHost; rule it out first) | `ostack info quota <project-id>`, `ostack logs nova-api --since <window>` |
| | compute service down or disabled | `ostack info service`, `ostack info hypervisor` |
| | placement has no candidates (inventory, allocation ratio, traits) | `ostack logs placement-api --since <window>` |
| | scheduler filters removed every host | `ostack logs nova-scheduler --since <window>`, `ostack logs nova-conductor --since <window>` |
| `VirtualInterfaceCreateException` or `Timeout waiting for ... network-vif-plugged` (`vif_plugging_timeout`) | network agent or OVN controller down | `ostack info agent` |
| | spawn timed out waiting for network-vif-plugged | `ostack logs nova-compute --since <window> --node <node>` |
| | port not bound (`binding_vif_type` is `binding_failed` or `unbound`) | `ostack info port <port-id>` |
| | neutron server or OVN DB slow or failing | `ostack logs neutron-server --since <window>`, `ostack cp-health` (`ovn-dbs-bundle`) |
| `MessagingTimeout`, `AMQP server ... unreachable` | rabbitmq unhealthy or partitioned | `ostack cp-health` (`rabbitmq-bundle`) |
| | controller overloaded or disk full | `ostack node <node> free`, `ostack node <node> df` |
| `DBConnectionError`, `OperationalError`, `Lost connection to MySQL server` | galera unhealthy or not synced | `ostack cp-health` (`galera-bundle`) |
| | disk full on a controller | `ostack node <node> df` |
| Volume attach or detach failed, volume stuck in `attaching` or `error` | volume state or attachment wrong | `ostack info volume <volume-id>` |
| | cinder backend or scheduler error | `ostack logs cinder-volume --since <window>`, `ostack logs cinder-scheduler --since <window>`, `ostack logs cinder-api --since <window>` |
| | compute side connection error | `ostack logs nova-compute --since <window> --node <node>` |
| Node full (`No space left on device`, services restarting) | filesystem full | `ostack node <node> df` |
| | memory pressure or recent reboot | `ostack node <node> free`, `ostack node <node> uptime` |
| 401 / 403 on every call | keystone or token problem | `ostack logs keystone --since <window>`, `ostack cp-health` |
| Image not found or download failed | glance or backend error | `ostack logs glance-api --since <window>` |
| Many APIs fail at once, 503 | haproxy, galera or rabbitmq down, quorum lost | `ostack cp-health` |

## Hints

- Follow the request path: `nova-api` -> `nova-conductor` ->
  `nova-scheduler` -> `placement-api` -> `nova-compute` -> `neutron-server`
  / `cinder-volume` / `glance-api`. The first service with an error is
  usually closest to the cause; later errors are often side effects.
- `No valid host` is logged by `nova-conductor`; the reason is usually in
  `nova-scheduler` (filters) or `placement-api` (no candidates) lines at the
  same time.
- Downstream services may log their own request IDs; an empty
  `--req-id` search there is not proof the request never arrived.
- A compute service `down` together with a `nova-compute` log that stopped
  points to the compute node itself: check `ostack node <node> uptime`.
- Instance HA deployments show `compute-unfence-trigger-clone` stopped on
  controllers by design; do not treat it as a cause on its own.

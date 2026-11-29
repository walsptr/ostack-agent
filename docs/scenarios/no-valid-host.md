# Scenario: instance ERROR / "No valid host"

A manual test scenario for the `openstack-rca` skill on RHOSP 17.1. It walks
the skill step by step (platform, symptoms, timeline, hypotheses, evidence,
conclusion) with the exact `ostack` commands and the output they print.

The scenario is fictional and runs from scrubbed fixtures in
`tests/fixtures/rhosp/scenario_no_valid_host/`. The CLI has no fixture mode:
`tests/test_scenario_no_valid_host.py` runs every command below through the
real CLI with a fake cloud and a strict fake ssh runner (only the node
wrapper requests shown here are answered), and checks that this document
lists exactly those commands and quotes their real output. Change both
together.

Setup used by the test: `config.yaml` with `platform: rhosp`, a reader cloud
and two nodes, `controller-0` (role `controller`) and `compute-0` (role
`compute`). The log window ends at 2026-01-20T09:00Z. Long lines end in
`...` where the CLI shortens them; a line with only `...` stands for lines
left out of this document.

Operator report: "Server app-db-01 went to ERROR right after I created it,
around 08:12 UTC."

## 0. Platform

```bash
ostack detect
```

```text
platform: rhosp | source: config
```

Platform is `rhosp`: use `.claude/skills/openstack-rca/references/rhosp.md`.

## 1. Symptoms

```bash
ostack info server 4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b
ostack events server 4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b
```

```text
status: ERROR
...
host: -
...
fault: code=500 message=No valid host was found. There are not enough hosts available.
created: 2026-01-20T08:12:03Z
...
project_id: 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d
start_time                  action  request_id                                user_id                           message
2026-01-20T08:12:03.000000  create  req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b  1f2e3d4c5b6a47988a9b0c1d2e3f4a5b  Error
```

The server never got a host (`host: -`) and the `create` action failed. Take
its `request_id` and `start_time` for the timeline.

## 2. Timeline

Follow the `create` request through the controller services with the
request ID from the events output, with a window that covers 08:12 UTC:

```bash
ostack logs nova-api --req-id req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b --since 2h
ostack logs nova-conductor --req-id req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b --since 2h
ostack logs nova-scheduler --req-id req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b --since 2h
```

```text
2026-01-20T08:12:03.112Z | controller-0 | nova-api | INFO | nova.osapi_compute.wsgi.server [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] 192.0.2.50 "POST /v2.1/servers HTTP/1.1" status: 202 len: 410 time: 0.8411
skipped (no log): compute-0
2026-01-20T08:12:04.512Z | controller-0 | nova-conductor | ERROR | nova.conductor.manager [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Failed to schedule instances: nova.exception_Remote.NoValidHost_Remote: No valid host was found. There are not enough hosts available.
2026-01-20T08:12:04.530Z | controller-0 | nova-conductor | WARNING | nova.scheduler.utils [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] [instance: 4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b] Setting instance to ERROR state.: nova.exception_Remote.NoValidHost_Remote: No valid host was found. There are not enough hosts available.
skipped (no log): compute-0
2026-01-20T08:12:04.201Z | controller-0 | nova-scheduler | INFO | nova.scheduler.manager [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Starting to schedule for instances: ['4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b']
2026-01-20T08:12:04.388Z | controller-0 | nova-scheduler | WARNING | nova.scheduler.filters.compute_filter [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] (compute-0.example.com, compute-0.example.com) ram: 171364MB disk: 366GB io_ops: 0 instances: 4 has not been heard from in a while
2026-01-20T08:12:04.389Z | controller-0 | nova-scheduler | INFO | nova.filters [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Filter ComputeFilter returned 0 hosts
2026-01-20T08:12:04.390Z | controller-0 | nova-scheduler | INFO | nova.filters [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Filtering removed all hosts for the request with instance ID '4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b'. Filter results: ['AvailabilityZoneFilter: (start: 1, end: 1)', 'ComputeFilter: (start: 1, end: 0)']
skipped (no log): compute-0
```

`skipped (no log): compute-0` is expected: the controller service logs do
not exist on a compute node. Merged in UTC: nova-api accepts the request
(08:12:03.112), the scheduler starts (08:12:04.201), the first WARNING is
ComputeFilter saying compute-0 "has not been heard from in a while"
(08:12:04.388), ComputeFilter returns 0 hosts (08:12:04.389), and the first
ERROR is NoValidHost in nova-conductor (08:12:04.512).

## 3. Hypotheses

From the `No valid host` row of the failure pattern table:

1. Project quota exceeded (normally a 403 at nova-api, so rule it out first).
2. No compute host both enabled and up (compute service down or disabled).
3. Placement returned no allocation candidates.
4. Scheduler or conductor service down.

## 4. Evidence

```bash
ostack info service
ostack info hypervisor
ostack info quota 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d
```

```text
id                                    binary          host                      zone      status    state  updated_at                  disabled_reason
1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c01  nova-compute    compute-0.example.com     nova      enabled   down   2026-01-20T07:41:30.000000  -
1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c02  nova-compute    compute-1.example.com     nova      disabled  up     2026-01-20T08:11:58.000000  maintenance: kernel update CHG-0042
1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c04  nova-conductor  controller-0.example.com  internal  enabled   up     2026-01-20T08:12:00.000000  -
1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c03  nova-scheduler  controller-0.example.com  internal  enabled   up     2026-01-20T08:12:01.000000  -
id                                    name                   state  status    type  host_ip     running_vms
2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d01  compute-0.example.com  down   enabled   QEMU  192.0.2.30  4
2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d02  compute-1.example.com  up     disabled  QEMU  192.0.2.31  0
service  resource              limit  in_use  reserved
compute  instances             10     3       0
compute  cores                 20     6       0
compute  ram                   51200  12288   0
...
```

- Quota: every row is below its limit (instances 3/10, cores 6/20, ram
  12288/51200), and nova-api answered 202, not 403: ruled out.
- Compute hosts: compute-0 is `enabled` but `down` (last heartbeat
  07:41:30, 30 minutes before the request) and compute-1 is `up` but
  `disabled` for maintenance: no host is both enabled and up. Together with
  the ComputeFilter lines: confirmed.
- Placement: the scheduler got as far as the filters with one host
  (`ComputeFilter returned 0 hosts` after `AvailabilityZoneFilter`), so
  placement did return a candidate: ruled out.
- Scheduler and conductor: both `enabled` and `up`, and both logged the
  request: ruled out.

## 5. Conclusion

The filled report, following `report-template.md`:

```text
# RCA: app-db-01 boot failed with "No valid host" (no usable compute host)

## Summary
At 2026-01-20T08:12:04Z the boot of server app-db-01 failed with NoValidHost
and the server is in ERROR. Root cause: no compute host both enabled and up;
compute-0 stopped reporting at 07:41:30 and compute-1 is disabled for
maintenance. The server is still in ERROR.

## Impact
Server app-db-01 (4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b) in project
6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d. Any new boot in zone nova fails the same
way while both compute hosts stay unusable. Start: 08:12:03Z or earlier
(compute-0 down since about 07:41:30Z). Still ongoing: yes.

## Timeline (UTC)
2026-01-20T07:41:30Z | compute-0 | nova-compute | - | last service heartbeat (ostack info service updated_at)
2026-01-20T08:12:03.112Z | controller-0 | nova-api | INFO | POST /v2.1/servers status: 202
2026-01-20T08:12:04.201Z | controller-0 | nova-scheduler | INFO | Starting to schedule for instances
2026-01-20T08:12:04.388Z | controller-0 | nova-scheduler | WARNING | compute-0 has not been heard from in a while (first WARNING)
2026-01-20T08:12:04.389Z | controller-0 | nova-scheduler | INFO | Filter ComputeFilter returned 0 hosts
2026-01-20T08:12:04.390Z | controller-0 | nova-scheduler | INFO | Filtering removed all hosts for the request
2026-01-20T08:12:04.512Z | controller-0 | nova-conductor | ERROR | Failed to schedule instances: NoValidHost (first ERROR)
2026-01-20T08:12:04.530Z | controller-0 | nova-conductor | WARNING | Setting instance to ERROR state

## Hypotheses
1. Project quota exceeded - ruled out
2. No compute host both enabled and up - confirmed
3. Placement returned no allocation candidates - ruled out
4. Scheduler or conductor service down - ruled out

## Evidence
- Project quota exceeded: ostack info quota 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d -> "compute  instances             10     3       0"
- Project quota exceeded: ostack logs nova-api --req-id req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b --since 2h -> "2026-01-20T08:12:03.112Z | controller-0 | nova-api | INFO | nova.osapi_compute.wsgi.server [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] 192.0.2.50 "POST /v2.1/servers HTTP/1.1" status: 202 len: 410 time: 0.8411"
- No compute host both enabled and up: ostack info service -> "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c01  nova-compute    compute-0.example.com     nova      enabled   down   2026-01-20T07:41:30.000000  -"
- No compute host both enabled and up: ostack info service -> "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c02  nova-compute    compute-1.example.com     nova      disabled  up     2026-01-20T08:11:58.000000  maintenance: kernel update CHG-0042"
- No compute host both enabled and up: ostack logs nova-scheduler --req-id req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b --since 2h -> "2026-01-20T08:12:04.389Z | controller-0 | nova-scheduler | INFO | nova.filters [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Filter ComputeFilter returned 0 hosts"
- Placement returned no allocation candidates: same scheduler output, ComputeFilter ran on one host -> "2026-01-20T08:12:04.390Z | controller-0 | nova-scheduler | INFO | nova.filters [req-7e3f1a2b-4c5d-4e6f-8a7b-9c0d1e2f3a4b 1f2e3d4c5b6a47988a9b0c1d2e3f4a5b 6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d - default default] Filtering removed all hosts for the request with instance ID '4b1e6f0a-2c3d-4e5f-8a9b-0c1d2e3f4a5b'. Filter results: ['AvailabilityZoneFilter: (start: 1, end: 1)', 'ComputeFilter: (start: 1, end: 0)']"
- Scheduler or conductor service down: ostack info service -> "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c03  nova-scheduler  controller-0.example.com  internal  enabled   up     2026-01-20T08:12:01.000000  -"

## Root cause
No compute host both enabled and up: nova-compute on compute-0 has not
reported since 07:41:30Z (state down) and compute-1 is disabled for
maintenance, so ComputeFilter removed the only candidate and nova-conductor
failed the boot with NoValidHost.

## Unknowns
- Why nova-compute on compute-0 went down: its nova-compute log and the
  node itself were not checked.
- Whether the compute-1 maintenance (CHG-0042) was planned to overlap with
  compute-0 being down.
- Two log lines are shortened by the CLI (ending in "..."); the full filter
  results were not seen.
- Controller service logs were searched on controller-0 only (compute-0 has
  none); other controllers are not in this config.

## Operator actions (not performed by the agent)
- [check] Find why nova-compute on compute-0 stopped reporting (ostack logs nova-compute --since 2h --node compute-0, ostack node compute-0 uptime).
- [fix] Bring nova-compute on compute-0 back up, or finish the compute-1 maintenance and enable its compute service.
- [mitigation] After a compute host is enabled and up, the owner rebuilds or deletes and recreates app-db-01.
```

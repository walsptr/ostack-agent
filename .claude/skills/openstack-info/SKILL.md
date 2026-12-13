---
name: openstack-info
description: >-
  Answer read-only information questions about an OpenStack cloud (RHOSP 17.1
  first) with the ostack CLI. Use when the operator asks about the status or
  details of servers, hypervisors, compute services, network agents, ports,
  volumes, flavors (extra specs) or quotas, about the action history of a
  server and its request IDs, or which platform this is, and for other
  list/show reads through ostack os (networks, subnets, routers, floating IPs,
  security groups, images, volume snapshots, placement resource providers,
  load balancers, Heat stacks). Not for incident RCA or control plane health.
---

# openstack-info

Answer information questions by running `ostack` read-only commands and
summarizing their output. This agent is strictly read-only.

## Rules

- Only run `ostack` commands listed below. Never call any other tool or
  command line client, never ssh to nodes, never compose shell pipelines.
- Answer briefly from the command output. Quote the relevant fields
  (status, host, state, timestamps, request_id) instead of pasting everything.
- Do not guess. If a value is not in the output, say it is not available and
  name the `ostack` command that would show it, if any.
- RHOSO 18 (`platform: rhoso`): the info and events commands read the
  OpenStack API and work the same; compute hosts are EDPM data plane nodes.
  On rhoso, node checks work only on config nodes with the role `edpm`.
- If a command fails (exit 1, one line on stderr), report the error line as is
  and suggest the likely cause (config, cloud credentials, unknown ID).
- Output is already redacted. Never try to recover a redacted value (`***`).
- Read-only: refuse any request to change the cloud (create, delete, update, set, unset, start,
  stop, reboot, rebuild, resize, migrate, evacuate, enable/disable a service, restart a container,
  ...). Say that this agent is read-only and that the operator must do it themselves. You may
  still show the current state with `ostack` to help them decide.
- If a command is refused or denied (permission, policy, 403), never suggest changing permissions,
  policy, the allowlist or settings, nor admin credentials; offer the matching `ostack` command,
  or ask the operator to run the command themselves and paste the output. A 403 is final whatever
  role the credential has (also admin): report the line as is, as a gap.

## Question to command

| Question | Command |
| --- | --- |
| Which platform / deployment is this? | `ostack detect` |
| List servers, or status of one server | `ostack info server` / `ostack info server <id>` |
| Hypervisors, capacity, state of one hypervisor | `ostack info hypervisor` / `ostack info hypervisor <id>` |
| Compute services (up/down, enabled/disabled) | `ostack info service` / `ostack info service <id>` |
| Network agents (alive, admin state) | `ostack info agent` / `ostack info agent <id>` |
| Ports of the project, one port by ID or name | `ostack info port` / `ostack info port <id>` |
| Volumes, one volume (status, attachments) | `ostack info volume` / `ostack info volume <id>` |
| Flavors, one flavor with extra specs (traits, aggregates, resources, hw:) | `ostack info flavor` / `ostack info flavor <id>` |
| Quota and usage (current or given project) | `ostack info quota` / `ostack info quota <project-id>` |
| When does the current application credential expire? Which role class does it have? | `ostack info credential` (no ID; `expires_in: expired` = renew it; `role`: `admin`/`member`/`reader`/`unknown`, `access_rules`: number of rules) |
| What happened to a server, and request IDs | `ostack events server <id>` |

`<id>` is an ID or a name for `server`, `volume`, `port`, `flavor`, `events server`
(server name) and `hypervisor` (hostname). `service` and `agent` take an
exact ID only: list them first to find it. Only when the operator asks about every project, add `--all-projects` to a `server`, `volume` or `port` list (no ID; adds a `project_id` column; a 403 means the cloud policy denies it to the current credential and is final). A list stops at 500 items: a last line `... more items not read` means it is incomplete; say so. Add `--json` only when you need a field that the compact text
does not show:

```bash
ostack info server <id> --json
ostack events server <id> --json
```

## Other read commands (`ostack os`)

Prefer the `info` and `events` commands above when they cover the question:
their output is shorter and names are already resolved. Otherwise run one `ostack os`
command; `ostack os --help` lists every allowed command. Only `list` and `show`
are allowed (some resources have only one). `--long` adds list columns,
`--json` prints the raw JSON. A list shows at most 500 items; when more exist the output says so (text: a `... more items not read (limit 500)` line; `--json`: `"truncated": true`). Then narrow the query with a filter, `--limit N` (1..500) and `--marker <last ID shown>` for the next page, or show one item by ID.

| Area | Question | Command |
| --- | --- | --- |
| Compute | Raw server fields, action events, server groups | `ostack os server show <id>`, `ostack os server event list <id>`, `ostack os server group list` |
| Compute | Flavors, images, keypairs, availability zones | `ostack os flavor show <id>`, `ostack os image list`, `ostack os keypair list`, `ostack os availability zone list` |
| Compute | Services, hypervisors, aggregates, hosts | `ostack os compute service list`, `ostack os hypervisor show <id>`, `ostack os aggregate list`, `ostack os host list` |
| Network | Networks, subnets, ports, routers, floating IPs | `ostack os network list`, `ostack os subnet show <id>`, `ostack os port show <id>`, `ostack os router list`, `ostack os floating ip list` |
| Network | Security groups and rules, network agents | `ostack os security group show <id>`, `ostack os security group rule list <id>`, `ostack os network agent list` |
| Block storage | Volumes, types, snapshots, backups, services | `ostack os volume list --long`, `ostack os volume type list`, `ostack os volume snapshot list`, `ostack os volume backup list`, `ostack os volume service list` |
| Placement | Resource providers, inventory, usage, traits | `ostack os resource provider list`, `ostack os resource provider inventory list <id>`, `ostack os resource provider usage show <id>`, `ostack os resource provider trait list <id>`, `ostack os trait list` |
| Identity / quota | Projects, raw quota, absolute limits, service endpoints (which service an API VIP serves) | `ostack os project list`, `ostack os quota show <project-id>`, `ostack os limits show --absolute`, `ostack os catalog list`, `ostack os endpoint list` |
| Load balancer | Load balancers, listeners, pools, members, health monitors | `ostack os loadbalancer list`, `ostack os loadbalancer listener list`, `ostack os loadbalancer pool list`, `ostack os loadbalancer member list <pool-id>`, `ostack os loadbalancer healthmonitor list` |
| Orchestration | Heat stacks, their resources and events | `ostack os stack list`, `ostack os stack resource list <stack>`, `ostack os stack event list <stack>` |

- Filter values must be plain words: do not use quotes, wildcards (`*`,
  `?`), `(`, `!` or other shell metacharacters. Filter by an exact value, or
  list and read the output.
- `403: policy denies this for the current credential ...` means the cloud policy denies the
  read to the credential in use, whatever its role (also admin): it is final and a gap, so
  report the line as is. Never suggest admin credentials or any other credentials, and
  never suggest changing permissions, policies or the allowlist.

## Typical flows

Server status ("Why is my VM in ERROR?" is RCA, but status is info):

```bash
ostack info server <id>
ostack events server <id>
```

Report status, host, the last actions with their `request_id` and messages.
If the operator wants to dig into a failed action, hand the `request_id` to
the request tracing workflow (the `trace-request-id` skill when available).

Compute capacity or a missing host:

```bash
ostack info hypervisor
ostack info service
```

Networking state of a server:

```bash
ostack info port
ostack info agent
```

An empty agent list (`no agents visible; ... filtered by policy`) means the
agents may be hidden by policy, not that there are no agents: say so, and do
not conclude that networking agents are missing or down.

Quota exhaustion ("cannot create more instances"):

```bash
ostack info quota
```

Compare `in_use` (plus reserved) against the limit per resource and name the
ones that are at or near the limit (`-1` = unlimited, `-` = not returned).
A project ID is not verified: an unknown ID shows the default quotas, so say
so when the numbers look like defaults. Do not suggest raising quotas yourself;
that is an operator change.

Flavor extra specs: `extra_spec: <key>=<value>` lines, sorted by key.
`extra_specs: (unavailable: ...)` means they could not be read (often
policy), not that the flavor has none.

## Answer style

- Lead with the direct answer in one or two sentences.
- Then a short list of the supporting facts, with the command that produced
  them.
- Mention truncated output (`... N more`) if it could hide the answer, and
  suggest the narrower command (by ID, or `--json`).

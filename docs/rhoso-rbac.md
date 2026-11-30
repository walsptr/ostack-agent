# RHOSO 18 read-only RBAC (preview)

Status: preview. The manifest and the steps below are **not verified in a
lab** (there is no RHOSO lab yet). RHOSO support in the `ostack` CLI is not
implemented yet; this document fixes the cluster-side security boundary
first, the same way the node wrapper was designed before the RHOSP adapter.

The agent reads the OpenShift cluster that hosts the RHOSO control plane
with one ServiceAccount, `ostack-agent-reader`, bound to one namespaced
Role in the `openstack` namespace. The manifest is
[`rhoso-rbac.example.yaml`](../rhoso-rbac.example.yaml) at the repository
root.

## What the Role allows

Only the verbs `get` and `list` (no `watch`, no write verbs, no `*`) on:

| API group | Resources |
|---|---|
| core (`""`) | `pods`, `pods/log`, `events` |
| `core.openstack.org` | `openstackcontrolplanes`, `openstackversions` |
| `dataplane.openstack.org` | `openstackdataplanenodesets`, `openstackdataplanedeployments` |

It is a `Role`, not a `ClusterRole`, and it does not use the built-in
`view`, `edit` or `admin` roles: `view` alone would add configmaps and
reads across every API group the operators install. There is no access to `secrets`, `configmaps`, `pods/exec`,
`pods/attach`, `pods/portforward`, any `proxy` subresource,
`serviceaccounts/token`, `nodes`, `roles`, `rolebindings` or impersonation.
This list is the only set of reads the future `platform/rhoso.py` adapter
may use; a new resource (for example a `nova.openstack.org` CR) needs a
reviewed change of the manifest.

## How the agent uses it

- The agent never uses `oc exec`, `oc rsh`, `oc debug`, `oc port-forward`
  or `oc proxy`, and never passes `--token` or `--kubeconfig` on the command
  line. `ostack_agent.readonly.check_oc_argv` rejects all of them in code.
  OpenStack API reads on RHOSO run the openstack client locally with a
  reader application credential, never inside a pod.
- The same guard mirrors this manifest: `get`/`describe` accept only the
  kinds the Role grants (`pods`, `events` and the four OpenStack CRs, with
  no API group other than the manifest's), `oc logs` accepts one pod only,
  and `-A`/`--all-namespaces` is rejected.
- `oc` reads the default kubeconfig of the `ostack-agent` user,
  `~ostack-agent/.kube/config`.
- CR status and pod logs read by the adapter still go through the secret
  redaction of the `ostack` CLI before they are printed. `get pods` returns
  the full pod spec, including literal `env` values, so pod output must be
  redacted too, not only logs.
- The Claude Code runtime profile (`runtime/claude-settings.json`) denies
  `Bash(oc:*)`, `Bash(kubectl:*)`, `Read(~/.kube/**)` and
  `Grep(~/.kube/**)`: the model reaches the cluster only through `ostack`.

## Credentials

- The ServiceAccount token is created by a cluster admin on the admin
  workstation, not on the runtime host, with `oc create token ... --duration`
  and a short lifetime (8h, at most 24h), renewed by the admin when it
  expires. There is no permanent token Secret (no Secret of type
  `kubernetes.io/service-account-token`), and the ServiceAccount sets
  `automountServiceAccountToken: false`.
- No cluster admin login ever exists on the runtime host: root there holds
  no kubeconfig. Only the token is handed over, over a secure channel, never
  by e-mail or chat and never into a file in the repository.
- The kubeconfig lives only in `~ostack-agent/.kube/config`, mode 600,
  owned by the `ostack-agent` user (directory `~ostack-agent/.kube` mode
  700). It is never in the repository or the deploy copy, and never in an
  operator's home directory.
- Root never writes, `chown`s or `chmod`s inside the `ostack-agent` home:
  the user controls those paths and could plant symlinks. The kubeconfig is
  written by the `ostack-agent` user itself (step 4), and the token is read
  from a hidden prompt, never passed on a command line.
- Never use `--insecure-skip-tls-verify`. If the API certificate is not
  trusted by the host, add its CA to the system trust store.

## 1. Apply the manifest (cluster admin)

On the admin workstation, review `rhoso-rbac.example.yaml`, then as a
cluster admin:

```sh
oc apply -f rhoso-rbac.example.yaml
oc get serviceaccount,role,rolebinding -n openstack ostack-agent-reader
```

## 2. Check the permissions (cluster admin)

`oc auth can-i` with impersonation needs cluster admin rights, so only the
admin runs these checks, on the admin workstation. Expected answers are in
the comments.

```sh
SA=system:serviceaccount:openstack:ostack-agent-reader
oc auth can-i list pods -n openstack --as "$SA"                          # yes
oc auth can-i get pods/log -n openstack --as "$SA"                       # yes
oc auth can-i get openstackcontrolplanes.core.openstack.org -n openstack --as "$SA"   # yes
oc auth can-i get secrets -n openstack --as "$SA"                        # no
oc auth can-i create pods/exec -n openstack --as "$SA"                   # no
oc auth can-i delete pods -n openstack --as "$SA"                        # no
oc auth can-i list pods -n default --as "$SA"                            # no
```

Every `no` above must stay `no`. Any `yes` for `get secrets`,
`create pods/exec` or `delete pods` means the binding is wrong: delete the
RoleBinding and do not hand out a token.

## 3. Create the token (cluster admin)

On the admin workstation, not on the runtime host:

```sh
oc create token ostack-agent-reader -n openstack --duration=8h
```

Hand the printed token to the operator of the runtime host over a secure
channel. Repeat steps 3 and 4 to renew the token when it expires. To revoke
access at once, delete the RoleBinding (or the ServiceAccount).

## 4. Write the kubeconfig (operator, runtime host)

As root on the runtime host (director or bastion). Every write happens as
the `ostack-agent` user, with a clean environment; the script refuses to
continue if `~/.kube` or `~/.kube/config` is a symlink, writes a new file
under `umask 077` and moves it into place (`mv -f` replaces a planted
symlink instead of following it). Paste the token at the hidden prompt. The
API URL is an example.

```sh
runuser -u ostack-agent -- env -i HOME=/home/ostack-agent PATH=/usr/bin:/bin bash -c '
set -eu
umask 077
cd "$HOME"
if [ -L .kube ] || [ -L .kube/config ]; then
  echo "refusing: ~/.kube or ~/.kube/config is a symlink" >&2
  exit 1
fi
mkdir -p .kube
chmod 700 .kube
IFS= read -rsp "Paste the token (hidden): " TOKEN
echo
tmp="$(mktemp .kube/config.XXXXXX)"
printf "%s\n" \
  "apiVersion: v1" \
  "kind: Config" \
  "clusters:" \
  "- name: rhoso" \
  "  cluster:" \
  "    server: https://api.rhoso.example.com:6443" \
  "users:" \
  "- name: ostack-agent-reader" \
  "  user:" \
  "    token: $TOKEN" \
  "contexts:" \
  "- name: ostack-agent-reader" \
  "  context:" \
  "    cluster: rhoso" \
  "    namespace: openstack" \
  "    user: ostack-agent-reader" \
  "current-context: ostack-agent-reader" > "$tmp"
mv -f "$tmp" .kube/config
'
```

`printf` is a bash builtin, so the token never appears in a process
argument list.

## 5. Verify as the agent user (`ostack-agent`)

The operator runs these reads from a shell as the `ostack-agent` user
(`sudo -iu ostack-agent`), not through Claude Code. They are the same reads
the adapter will make, and every one passes `readonly.check_oc_argv`.

```sh
oc get openstackcontrolplane -n openstack -o json
oc get openstackversion -n openstack -o json
oc get openstackdataplanenodeset -n openstack -o wide
oc get openstackdataplanedeployment -n openstack -o wide
oc get pods -n openstack -o wide
oc get events -n openstack -o json
oc logs nova-api-0 -n openstack -c nova-api --since=1h --tail=200
```

A read of anything else (for example secrets) must fail with `Forbidden`;
the admin checks that in step 2.

# ostack-node-wrapper — installation (RHOSP 17.1 nodes, RHOSO 18 EDPM compute nodes)

`ostack-node-wrapper.sh` is an SSH `ForceCommand` wrapper. It gives the
`ostack-agent` host a small, fixed, read-only command set on overcloud nodes.
It never runs arbitrary commands: the requested command comes only from
`SSH_ORIGINAL_COMMAND`, is checked against a character allowlist, split into
plain words (no `eval`, no glob, no variable expansion) and dispatched to a
fixed table. Log files are resolved from a fixed service table, never from a
path sent by the caller. The wrapper itself does not run as root. Only the
two control plane checks (`cp pacemaker`, `cp containers`, step 6) use
`sudo`, and each is limited by its own sudoers rule to one exact, read-only
argv.

Steps 1 to 8 are written for RHOSP 17.1 (TripleO) overcloud nodes. On
RHOSO 18 the wrapper goes only on EDPM data plane compute nodes, with the
differences listed in
[RHOSO 18 EDPM compute nodes](#rhoso-18-edpm-compute-nodes) (not verified in
a lab).

On RHOSP 17.1 the recommended way is the Ansible playbook in
[Install with Ansible (recommended)](#install-with-ansible-recommended); it
does steps 1 to 6 and the `version` check of step 8 on every node of one
inventory group, but not the sudo checks of step 7. The manual steps 1 to 8
stay below as the reference for what it does.

## Install with Ansible (recommended)

`node-wrapper/install.yml` installs the wrapper and `node-wrapper/uninstall.yml`
removes it again. Both read their fixed values from
`node-wrapper/install-vars.yml` (the same values as the manual steps below).
Only the operator runs them, as the TripleO `stack` user on the director, from
a checkout of this repository. The agent never runs these playbooks: its
runtime profile denies `ansible` and `ansible-playbook`, and no skill or
`ostack` command calls them.

### Inputs

- `ostack_target_group`: one inventory group that exists and is not empty,
  for example `Controller`, `Compute` or a custom role such as
  `ControllerSriov` (on RHOSO 18, the group of EDPM compute nodes, see
  below). Not `all`, `ungrouped` or a pattern. The group names come from
  the TripleO roles of the stack, so they differ between clouds: a TripleO
  inventory may name the compute group `ComputeInstanceHA` (Instance HA) or
  after another custom role instead of `Compute`. Any role group that exists
  and is not empty works. List the groups of the inventory read-only with
  `ansible-inventory -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml --graph`.
- `ostack_agent_addr`: the IPv4 address of the agent host as the nodes see it
  (one dotted quad, no host name, CIDR or list). It goes into the
  `from="..."` option of the key line (step 3).

Optional inputs of `install.yml`:

- `-e ostack_agent_pubkey_file=<path>`: the absolute path of a file on the
  director with exactly one line `ssh-ed25519 <key> [comment]`, without key
  options: the public half of the agent's dedicated key
  `~/.ssh/id_ed25519_ostack_ro.pub` of `ostack-agent`. Optional: the default
  is `/var/lib/ostack-agent/ostack-ro.pub`, the root-owned copy (directory
  `root:root 0755`, file `root:root 0644`) that
  `runtime/setup-runtime-user.sh` writes on the agent host, so `stack` can
  read it without access to the home of `ostack-agent` and nobody copies the
  key by hand. Set it only when the agent host is not the director (copy the
  public key to the director first) or the key lives elsewhere; `-e` always
  wins over the default. The playbook checks the file and its content the
  same way either way.
- `-e '{"ostack_skip_ssh_verify": true}'` skips the ssh check at the end
  (`ssh ... ostack-ro@<node> version`) when the agent host is not the
  director. It must be a JSON boolean as written here;
  `-e ostack_skip_ssh_verify=true` is a string and the playbook stops. Then run the check by hand, see the limits below.
- `-e ostack_controller_group=<group>` names the controller group that gets
  the sudoers file (step 6). The default is `Controller`; set it for a custom
  controller role, for example `-e ostack_controller_group=ControllerSriov`.

### Install

`runtime/install.sh --agent-addr <IPv4>` (README, "One command") runs the
steps below for the `Controller` and `Compute*` groups of the inventory
(`--check --diff`, the real run and a second run that must report
`changed=0`); run them by hand for custom roles or another agent host.

Run as `stack` on the director, from the root of the repository checkout
(`<stack>` is the overcloud stack name, `overcloud` by default). First a dry
run with `--check`, then the real run:

```sh
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/install.yml \
    -e ostack_target_group=Controller \
    -e ostack_agent_addr=192.0.2.10 \
    --check
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/install.yml \
    -e ostack_target_group=Controller \
    -e ostack_agent_addr=192.0.2.10
```

Repeat with `-e ostack_target_group=Compute` (or the compute role group of
the inventory, for example `-e ostack_target_group=ComputeInstanceHA`, and
every other role whose nodes the agent should reach). For a custom
controller role:

```sh
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/install.yml \
    -e ostack_target_group=ControllerSriov \
    -e ostack_agent_addr=192.0.2.10 \
    -e ostack_controller_group=ControllerSriov
```

When the agent host is not the director, copy the agent's public key to the
director and name it explicitly (together with the ssh check opt-out):

```sh
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/install.yml \
    -e ostack_target_group=Controller \
    -e ostack_agent_addr=192.0.2.10 \
    -e ostack_agent_pubkey_file=/home/stack/id_ed25519_ostack_ro.pub \
    -e '{"ostack_skip_ssh_verify": true}'
```

The recommended order:

1. `--check` first. On a new node some tasks are skipped in check mode
   because `ostack-ro` and the wrapper do not exist yet: the ACL tasks
   (step 5), the `sshd -T` check of `ostack-ro` while the `Match` block is
   only predicted, the sha256 check of the wrapper and the ssh `version`
   check. A clean `--check` is therefore not the full proof.
2. The real run. The play uses `serial: 1` and `any_errors_fatal`: one node
   at a time, and the first failure stops the run, so at most one node is
   left half done.
3. A second real run must report 0 changed on every node (`changed=0` in the
   play recap). Anything else means something on the node changed the setup
   again.
4. On controllers, run step 7 on the node (the playbook only checks the
   sudoers syntax with `visudo -cf`). Then check from the agent host with
   step 8 (`ssh ostack-ro@<node> version` and the `ostack` commands).

The log ACLs of step 5 go in a few steps, so thousands of rotated `*.gz`
files do not mean thousands of tasks: `ansible.posix.acl` on the log root
(`x`) and on each service directory (`rX` and default `rX`), then, per
service directory, one read-only `find` (entry types, symlinks not followed)
and one read-only `getfacl --absolute-names --physical --recursive` (both
also in `--check`), and `setfacl --physical -m u:ostack-ro:rX` (and
`-d -m u:ostack-ro:rX` on subdirectories) in batches of 200 paths, only on
the regular files and real directories that still lack the entry. An entry
whose `#effective:` permissions are cut by the ACL mask (a file created with
no group read bit) counts as missing: `setfacl -m` recalculates the mask, as
the acl module did, which also changes the group bits that `ls -l` shows.
`setfacl` has no recursive option there, never follows a symlink and never
runs in `--check`; there the task "Report the log ACL entries of the
read-only user to add" prints only the number of paths and shows `changed`
when there is anything to add. A second run selects 0 paths and runs no
`setfacl`. A log path whose name is not valid UTF-8 (or that getfacl prints
with an escape the filter does not know) is skipped by the filter and gets
no ACL entry; check such a path by hand with
`getfacl --absolute-names --physical /var/log/containers/<service>/<file>`
and, if the agent must read it, grant the entry by hand with
`setfacl --physical -m u:ostack-ro:rX -- <path>` (on a directory also
`setfacl --physical -d -m u:ostack-ro:rX -- <path>`).

### Remove

`uninstall.yml` takes the same group and agent address, no public key:

```sh
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/uninstall.yml \
    -e ostack_target_group=Controller \
    -e ostack_agent_addr=192.0.2.10 \
    --check
ansible-playbook -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml node-wrapper/uninstall.yml \
    -e ostack_target_group=Controller \
    -e ostack_agent_addr=192.0.2.10
```

It removes the key file first (so the key never works without the forced
command), then the `Match` block, the sudoers file and the wrapper, then the
log ACL entries, the home and the `ostack-ro` user. When the line right above
the marked block is exactly the old comment line
`# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)` of a manual
install, it goes before the block (task "Remove the old manual comment line
above the Match block", with its own backup and `sshd -t` validation); other
lines stay. Re-running `install.yml` on a node that was already adopted does
not remove that line; `uninstall.yml` does.

The log ACL entries go in a few steps, so thousands of rotated `*.gz` files
do not mean thousands of tasks: `ansible.posix.acl` on the log root and on
each service directory, then one read-only
`getfacl --absolute-names --physical --recursive --skip-base` per service
directory (also in `--check`) and `setfacl --physical -x u:ostack-ro` (and
`-x d:u:ostack-ro` on directories) in batches of 200 paths, only on the paths
that have an entry of `ostack-ro`. `setfacl` has no recursive option there,
never follows a symlink and never runs in `--check`; there the task "Report
the log ACL entries of the read-only user to remove" prints only the number
of paths and shows `changed` when there is anything to remove. A log path
whose name is not valid UTF-8 (or that getfacl prints with an escape the
filter does not know) is skipped by the filter and keeps its ACL entry of
`ostack-ro`. `uninstall.yml` deletes the `ostack-ro` user after the ACL step,
so find and remove such entries by hand **before** running `uninstall.yml`:
find them with
`getfacl --absolute-names --physical --recursive --skip-base /var/log/containers/<service>`
and remove them with `setfacl --physical -x u:ostack-ro -- <path>` (on a
directory also `setfacl --physical -x d:u:ostack-ro -- <path>` for the default
entry). After `uninstall.yml`, getfacl shows the numeric uid instead of the
name and `u:ostack-ro` no longer resolves: note the uid first with
`id -u ostack-ro` and then use `u:<uid>` and `d:u:<uid>` instead.

### Nodes where the Match block was added by hand

The playbooks mark their block in `sshd_config` with two comment lines,
`# BEGIN ostack-agent read-only access (node-wrapper/install.yml)` and
`# END ...`. A block added by hand with the manual step 4 has no such lines.
Before it changes anything on a node (before the wrapper, the user, the key,
the ACLs and sudoers), `install.yml` reads `sshd_config` and looks for
`Match` lines that name `ostack-ro` outside the marked block (the keyword
in any case, for example `match user ostack-ro` or
`Match User ostack-ro,backup`):

- **Adopted.** Exactly one such block, no marked block, its lines are exactly
  the 12 lines of step 4 (only leading and trailing spaces may differ, no
  comment or blank line inside), and it is the last block of the file (only
  blank lines after it). The playbook replaces it with the marked block in
  one write, with a backup, `sshd -t` validation, the reload and the
  `root` settings check as for a new block. When the line right above the
  block is exactly the old comment line
  `# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)` (only trailing
  spaces may differ), that line is removed in the same write; any other line
  (another comment, or this comment with a blank line before the block)
  stays. `--check --diff` shows the two marker lines being added (task
  "Replace the unmarked Match block by the marked block"); a second real run
  reports 0 changed.
- **Stop.** Any other case: the lines differ, it is not the last block,
  there is more than one, a marked block is there too, or the marker lines
  are broken (not exactly one `BEGIN` before one `END`). The play stops on
  that node with "cannot adopt" and nothing on the node is changed. Fix
  `sshd_config` by hand as root (back it up first, keep exactly one block of
  step 4 at the end of the file, `sshd -t && systemctl reload sshd`), then
  run the playbook again.

When an earlier `Match all` block or a `Match User` block with a wildcard
pattern (for example `Match User ostack-*`) can also apply to `ostack-ro`,
`install.yml` only warns with their number (task "Warn about earlier Match
blocks that may apply to the read-only user") and does not stop; the
`sshd -T` check of `ostack-ro` after the reload decides. A `sshd_config` with
CRLF line endings is adopted with the marked block written with LF line
endings, as blockinfile writes it (the lines above it keep their CRLF).

`uninstall.yml` never removes a block without the markers. When it finds
one (or broken marker lines) it stops before any change, before the key
file is removed. Either remove the key file
`/etc/ssh/authorized_keys/ostack-ro` and then the block by hand (back up
`sshd_config`, `sshd -t && systemctl reload sshd`) and run `uninstall.yml`
again, or run `install.yml` first so that it adopts an exact block, then
`uninstall.yml`.

The adoption (`install.yml`) and the removal of the old comment line
(`uninstall.yml`) stop on that node without changing `sshd_config` (no
write, no backup, no reload) when `sshd_config` was changed by someone else
during the play ("sshd_config changed since the start of the play"); run
the playbook again.

### Prerequisites and limits

- **Re-run after every deploy.** Run `install.yml` again after every
  `openstack overcloud deploy`, minor update or upgrade: TripleO can rewrite
  `sshd_config` and remove or move the `Match` block (see
  [Overcloud deploy may remove the block](#overcloud-deploy-may-remove-the-block)).
  An old block that is no longer the last block of `sshd_config` is not moved
  automatically: the playbook stops and leaves `sshd_config` unchanged. Fix it
  by hand as in step 4 (move the block to the end), then run the playbook
  again. When `sshd_config` has an `Include` line the playbook refuses to
  change anything; use the manual step 4 then.
- **sudoers only on controllers.** The sudoers file of step 6 is installed
  only on hosts of the controller group (`ostack_controller_group`). On
  compute nodes `cp containers` and `cp pacemaker` answer `check failed`;
  that is expected.
- **The ssh check runs on the director.** The last check runs
  `ssh ... ostack-ro@<node> version` on localhost (the director) as the
  `ostack-agent` user: `become` goes from `stack` to root only, and root runs
  `/usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i
  HOME=/home/ostack-agent PATH=/usr/bin:/bin /usr/bin/ssh ...` (a clean
  environment, nothing of `stack` is passed on). The TripleO default sudo
  rule of `stack`, `(root) NOPASSWD: ALL`, is enough; no sudo rule to
  `ostack-agent` is needed (this root plus `runuser` path is not verified in
  a lab yet). The `known_hosts` of `ostack-agent`
  must already have the host key of every node under the address in the
  inventory (`StrictHostKeyChecking=yes`), and its ssh configuration must
  select the agent key for that address (README, ssh access). If the agent
  host is not the director, or this check cannot work, use
  `-e '{"ostack_skip_ssh_verify": true}'` and run
  `ssh ostack-ro@<node> version` by hand as `ostack-agent` on the agent host
  (it must print `ostack-node-wrapper 2`).
- **Backups pile up.** Every run that changes `sshd_config` leaves a backup
  `/etc/ssh/sshd_config.<pid>.<timestamp>~` next to it. Remove old ones by
  hand after you have verified the node.
- **sshd check with restore.** After the reload the playbook compares the
  global sshd settings of `root` before and after (`sshd -T`). If they
  differ, the playbook restores the backup, reloads sshd and stops. If
  `sshd -T` itself fails after the reload, or the run is interrupted between
  the change and that check, the playbook stops without a restore; recover
  by hand as root on the node: restore the newest backup
  (`cp -a /etc/ssh/sshd_config.<pid>.<timestamp>~ /etc/ssh/sshd_config`), run
  `sshd -t`, then `systemctl reload sshd`, and compare
  `sshd -T -C user=root,host=agent,addr=192.0.2.10` with step 4.
- **Uninstall limits.** `uninstall.yml` removes the key file before anything
  else. A `ostack-ro` user that comes from SSSD/LDAP and not from
  `/etc/passwd` cannot be removed: `userdel` fails and the run stops, nothing
  else is forced. A user with running processes also makes the run fail
  (no `force`); stop the processes and run it again. When the user was
  already removed by hand, its ACL entries remain with a numeric uid and must
  be removed by hand (`getfacl`/`setfacl -x`).

### With Ansible on RHOSO 18 EDPM nodes

**Not verified in a lab.** The same `install.yml` and `uninstall.yml` can
run against EDPM compute nodes with the data plane inventory that the
operator already uses for those nodes, and the group of EDPM compute nodes
in that inventory as `ostack_target_group`. No sudoers file is installed
as long as these nodes are not in the group named by
`ostack_controller_group` (`Controller` by default), as required in
[RHOSO 18 EDPM compute nodes](#rhoso-18-edpm-compute-nodes). If the
`sshd_config` that edpm-ansible writes has an `Include` line, the playbook
changes nothing and the manual EDPM steps apply. The playbook
grants the log ACLs on every directory of step 5 that exists on the node,
which can be more than the `nova` directory alone of the manual EDPM steps;
use the manual EDPM steps when that matters. The inventory and its
Ansible user belong to the operator: the agent never uses the `cloud-admin`
user or its ssh key, it only logs in as `ostack-ro` with its own key. An `OpenStackDataPlaneDeployment` can undo the setup, so run the
playbook again after every deployment.

## Manual steps (reference)

Run every step below as root on each node. Examples use placeholders
(`192.0.2.10` is a documentation address); replace them with your values.

## 1. Install the wrapper

```sh
install -o root -g root -m 0755 ostack-node-wrapper.sh /usr/local/bin/ostack-node-wrapper
```

The file must be owned by root and not writable by anyone else.

Upgrading: nodes that already have the wrapper must get the new script with
the same `install` command (protocol version stays `2`; service names and
commands are unchanged). Since this release `placement-api` reads
`placement/placement.log` (the file RHOSP 17.1 actually writes); an older
wrapper always answers `log not available` for it. The ACLs in step 5 already
cover the `placement` directory, so nothing else changes. Since this release
`grep-req` also searches the plain rotated file `<file>.1`; an older wrapper
searches the current file only. The default ACLs in step 5 already apply to
files created by log rotation, so reinstalling the script is enough. Since
this release `tail` also reads `<file>.1` when the current file has fewer
than N lines (a log that was just rotated, often empty); an older wrapper
returns the current file only, so `ostack logs <service> --since 3d` can
print `(no matching log lines)` right after a rotation. Reinstall the script
(or run the playbook again) on every node to get it.

## 2. Create the read-only user

```sh
useradd --system --create-home --home-dir /var/lib/ostack-ro --shell /bin/bash \
    --comment "ostack-agent read-only" ostack-ro
chown root:root /var/lib/ostack-ro
chmod 0755 /var/lib/ostack-ro
```

The login shell must be a real shell (`/bin/bash`), because sshd runs the
forced command through it. The account has no password and no sudo rights
other than the two exact-argv rules in step 6; do not add it to `wheel`,
`docker`, `root`, `haclient` or any other admin or cluster group. The home
directory is owned by root so the user cannot create its own `~/.ssh` files.

## 3. Install the SSH key in a root-owned file

Keep the agent's public key outside the user's home, in a file only root can
change, with the forced command and `restrict` (disables PTY, port/agent/X11
forwarding and `~/.ssh/rc`):

```text
restrict,from="192.0.2.10",command="/usr/local/bin/ostack-node-wrapper" ssh-ed25519 AAAA...placeholder ostack-agent
```

```sh
install -d -o root -g root -m 0755 /etc/ssh/authorized_keys
install -o root -g root -m 0644 authorized_keys /etc/ssh/authorized_keys/ostack-ro
```

The key options are a second layer only. The real control is `ForceCommand`
in the sshd `Match` block below, which applies whatever key file is used.

## 4. Enforce it in sshd

On RHOSP 17.1 (TripleO) nodes `/etc/ssh/sshd_config` is managed by TripleO
and has no `Include /etc/ssh/sshd_config.d/*` line, so a drop-in in
`/etc/ssh/sshd_config.d/` is not read on TripleO nodes. Check first:

```sh
grep -i '^Include' /etc/ssh/sshd_config
```

If it prints nothing (the TripleO case), back up the file and add the `Match`
block at the end of `/etc/ssh/sshd_config`, after every other line (a `Match`
block lasts until the next `Match` or the end of the file):

```sh
cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-ostack-$(date -u +%Y%m%dT%H%M%SZ)
```

Use a drop-in in `/etc/ssh/sshd_config.d/` only when `sshd_config` really has
an `Include` line for that directory, and only if the drop-in is included
before any other `Match` block.

```text
Match User ostack-ro
    AuthorizedKeysFile /etc/ssh/authorized_keys/%u
    ForceCommand /usr/local/bin/ostack-node-wrapper
    AuthenticationMethods publickey
    PermitTTY no
    DisableForwarding yes
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTunnel no
    PermitUserRC no
```

`PermitUserEnvironment` is not allowed inside a `Match` block; it must stay
`no` (the default) at global scope. Do not add `BASH_ENV`, `ENV`, `SHELLOPTS`,
`BASH_FUNC_*` or `LOG_ROOT` to `AcceptEnv`. Where `sshd_config.d` is
included, the `AcceptEnv LANG LC_*` line in RHEL's
`/etc/ssh/sshd_config.d/50-redhat.conf` is harmless: the wrapper sets
`LC_ALL=C` before any input check. On TripleO nodes that file is not read;
check the effective global `AcceptEnv` with
`sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10 | grep -i acceptenv`
(only `LANG`/`LC_*` style names are acceptable). The wrapper starts with `bash -p` (ignores
`BASH_ENV`, `SHELLOPTS` and exported functions), sets a fixed
`PATH=/usr/sbin:/usr/bin`, and its log root is a constant that cannot be
overridden from the environment.

Check and reload:

```sh
sshd -t && systemctl reload sshd
sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10 | grep -Ei 'forcecommand|authorizedkeysfile'
```

Both lines must show the wrapper and `/etc/ssh/authorized_keys/%u`.

Also check that other users are unchanged: run the same command for a normal
user before and after adding the block and compare the global settings:

```sh
sshd -T -C user=root,host=agent,addr=192.0.2.10 | grep -Ei 'passwordauthentication|permitrootlogin|banner|x11forwarding'
```

### Overcloud deploy may remove the block

A later `openstack overcloud deploy` (also a minor update or an upgrade) runs
the TripleO sshd configuration again and can overwrite `sshd_config`, which
removes the `Match` block. The wrapper is then no longer forced for
`ostack-ro`. After every deploy, update or upgrade, verify again on each node
with the `sshd -T -C user=ostack-ro,...` command above and re-add the block
if it is gone. The safest default is this manual append plus that check after
every deploy.

Persistent route through TripleO (not verified in a lab). The cloud owner can
put the `Match` block into the TripleO Heat parameters so that every deploy
writes it. This is a cloud configuration change owned by the cloud owner: it
goes into the owner's own environment file and needs an `overcloud deploy`.

- `SshServerOptionsOverrides`, if your tripleo-heat-templates version has it
  (check with
  `grep -rl SshServerOptionsOverrides /usr/share/openstack-tripleo-heat-templates/deployment/sshd/`),
  merges the given keys into the default options. Prefer it.
- `SshServerOptions` replaces the whole default dict, it does not merge. Start
  from the template defaults in
  `/usr/share/openstack-tripleo-heat-templates/deployment/sshd/` (and any
  value you already set), then add the `Match` key. Never pass only the
  `Match` block: that drops the other defaults.
- Do not add options that weaken sshd: no `PermitUserEnvironment yes`, no
  extra `AcceptEnv` entries.
- TripleO renders the options as `key value` lines and the `Match` key may
  not end up last. Any option written after it (for example
  `PasswordAuthentication`, `Banner` or `PrintMotd` from other parameters)
  would then apply only to `ostack-ro` and silently revert that global
  setting for every other user.
- This route is not verified in a lab. After the deploy, on every node:
  - check with `sshd -t` and the `sshd -T -C user=ostack-ro,...` command
    above;
  - confirm that `Match User ostack-ro` is the last block in the generated
    `/etc/ssh/sshd_config`, with no global option after it
    (`grep -n -A20 '^Match' /etc/ssh/sshd_config` and
    `tail -n 20 /etc/ssh/sshd_config`);
  - compare the global settings of a normal user before and after the
    deploy with the `sshd -T -C user=root,...` command above.
- If the `Match` block is not last, or any global setting changed, do not use
  this route: remove the parameter and use the manual append instead.

Example environment file (placeholder values only):

```yaml
parameter_defaults:
  SshServerOptionsOverrides:
    Match User ostack-ro:
      AuthorizedKeysFile: /etc/ssh/authorized_keys/%u
      ForceCommand: /usr/local/bin/ostack-node-wrapper
      AuthenticationMethods: publickey
      PermitTTY: 'no'
      DisableForwarding: 'yes'
      AllowTcpForwarding: 'no'
      AllowAgentForwarding: 'no'
      AllowStreamLocalForwarding: 'no'
      X11Forwarding: 'no'
      PermitTunnel: 'no'
      PermitUserRC: 'no'
```

It has not been verified either whether a deploy keeps the `ostack-ro` user,
the key file, the log ACLs (step 5) and the sudoers file (step 6); check them
after every deploy too.

## 5. Grant read access to the logs with ACLs

TripleO containers write logs under `/var/log/containers`. Give `ostack-ro`
read access only to the service directories the wrapper knows, without
changing owners or modes. The default ACL makes new files (for example after
log rotation) readable too:

```sh
setfacl -m u:ostack-ro:x /var/log/containers
for d in nova placement neutron keystone glance cinder libvirt openvswitch; do
    p="/var/log/containers/$d"
    [ -d "$p" ] && [ ! -L "$p" ] || continue
    setfacl -R -P -m u:ostack-ro:rX "$p"
    setfacl -R -P -d -m u:ostack-ro:rX "$p"
done
```

`x` alone on `/var/log/containers` lets the user reach those directories
without listing the others. `libvirt/` and `openvswitch/` exist only on
compute nodes (the `libvirt` and `ovn-controller` logs). The guard line
skips a directory that is missing (for example `libvirt/` and
`openvswitch/` on a controller) or is a symlink, so the loop runs without
errors on every role and never creates a directory, like `install.yml`.
`-P` (`--physical`) makes the recursive `setfacl` never follow a symlink,
neither as its argument nor to a directory inside, so it stays under
`/var/log/containers`. The recursive ACL on
`libvirt/` also covers `libvirt/qemu/*.log` (qemu command lines), but
`ostack-ro` can only run the ForceCommand wrapper, which serves the fixed path
`libvirt/virtqemud.log` and nothing else. If logrotate recreates
files with a mode that has no group read bit, the ACL mask hides the entry;
check with `getfacl` after the first rotation. If SELinux denies the reads, check
`ausearch -m avc -ts recent`; do not disable SELinux.

## 6. Control plane status with two sudoers rules (`cp pacemaker`, `cp containers`)

`crm_mon` needs either root or membership of the `haclient` group. Do **not**
add `ostack-ro` to `haclient`: Pacemaker ACLs are disabled by default, and
then every `haclient` member has full write access to the cluster
configuration (CIB) through `cibadmin`, `crm_resource` and friends. The
overcloud containers run under root's podman, so listing them also needs
root. Instead, create one file with exactly two rules, each allowing one exact
argv:

```sh
cat > /etc/sudoers.d/ostack-ro <<'SUDOERS'
ostack-ro ALL=(root) NOPASSWD: /usr/sbin/crm_mon --one-shot --inactive
ostack-ro ALL=(root) NOPASSWD: /usr/bin/podman ps --all --format {{.Names}}|{{.Status}}
SUDOERS
chown root:root /etc/sudoers.d/ostack-ro
chmod 0440 /etc/sudoers.d/ostack-ro
visudo -cf /etc/sudoers.d/ostack-ro
```

On compute nodes (no pacemaker) the `crm_mon` rule is harmless; you may
leave it out.

- Because each rule lists the full argument list, sudo refuses the binary
  with any other argument (`crm_mon --as-xml`, `podman exec`,
  `podman ps --format {{.Command}}`, `podman ps` without arguments, and so
  on). Never shorten a rule to the bare binary path or add `*`.
- Both argvs are fixed in the wrapper and contain no caller input, and sudo
  resets the environment (`env_reset`, RHEL default), so the caller cannot
  influence what runs as root.
- `NOEXEC` is not used: podman must start helper programs (`conmon`,
  `crun`/`runc`) and `NOEXEC` (an `LD_PRELOAD` shim) can break it or have no
  effect on Go binaries. The exact argv is the restriction.
- The podman format template prints only the container name and status.
  Columns such as COMMAND, Labels or Mounts are never requested because they
  can contain secrets.
- Escaping: in sudoers command arguments `,` `:` `=` `\` must be escaped
  with `\`, `#` can start a comment, and `*` `?` `[` `]` are wildcards.
  Neither rule uses any of them (`{`, `}`, `.`, `|`, `-` are literal), so no
  escaping is needed. If you ever change the template, change the wrapper
  constant `PODMAN_FORMAT` and this rule together and keep the template free
  of spaces and of the characters above.
- The wrapper always calls `sudo -n` (never prompts) under
  `timeout -k 5 15`; when a rule is missing it reports `check failed`.
- Make sure `/etc/sudoers` includes `/etc/sudoers.d` (RHEL default
  `#includedir /etc/sudoers.d`) and that the drop-in name contains no `.` or
  `~` (sudo skips such files).

## 7. Verify the sudo rules on the node

As root on the node, check that the rules are listed and that both commands
work exactly as the wrapper runs them:

```sh
sudo -l -U ostack-ro
runuser -u ostack-ro -- /usr/bin/sudo -n /usr/sbin/crm_mon --one-shot --inactive
runuser -u ostack-ro -- /usr/bin/sudo -n /usr/bin/podman ps --all --format '{{.Names}}|{{.Status}}'
runuser -u ostack-ro -- /usr/bin/sudo -n /usr/bin/podman ps   # must be refused
```

The first two `runuser` commands must print the cluster status and the
container list without a password prompt; the last must fail with a sudo
error.

## 8. Verify

From the agent host:

```sh
ssh -i <key> ostack-ro@<node> version          # ostack-node-wrapper 2
ssh -i <key> ostack-ro@<node> list-services
ssh -i <key> ostack-ro@<node> tail nova-compute 20
ssh -i <key> ostack-ro@<node> cp pacemaker      # controllers only
ssh -i <key> ostack-ro@<node> cp containers
ssh -i <key> ostack-ro@<node> 'cat /etc/passwd' # must be rejected (exit 2)
ssh -t -i <key> ostack-ro@<node>                # must not give a shell
```

TripleO nodes show the `/etc/issue` banner (sshd `Banner`) on every ssh
connection. ssh prints the banner on stderr, not stdout; the wrapper output
is only on stdout. For a manual check add `2>/dev/null` (for example
`ssh -i <key> ostack-ro@<node> version 2>/dev/null`) or ignore the banner
text. `ostack` parses stdout only and uses stderr only as a short hint when
ssh fails (exit 255). Do not turn the banner off for this.

## RHOSO 18 EDPM compute nodes

**Not verified in a lab.** These notes follow the RHOSO 18 design and the
wrapper code, but no step has been run on a real EDPM node yet. Check every
result as described below.

### Which nodes

On RHOSO 18 the wrapper is installed only on EDPM data plane compute nodes
(RHEL 9 hosts managed by an `OpenStackDataPlaneNodeSet`). In the agent's
`config.yaml`, give the role `edpm` (case-sensitive, lower case; `EDPM` or
`Edpm` is not accepted as that role) only to EDPM compute hosts that already
have this wrapper as `ForceCommand` for `ostack-ro`. Never give it to an
OpenShift node or a control plane node: the agent reaches the control plane
only through read-only `oc` calls, never over ssh, and the wrapper is never
installed there.

Example `config.yaml` (placeholder values only):

```yaml
platform: rhoso
ssh_user: ostack-ro
nodes:
  - name: edpm-compute-0
    address: 192.0.2.31
    roles: [edpm]
  - name: edpm-compute-1
    address: 192.0.2.32
    roles: [edpm]
```

The agent never uses the `cloud-admin` user or its ssh key (the Ansible user
of EDPM), and never uses `oc debug node`, `oc rsh` or `oc exec` to reach a
node. It logs in only as `ostack-ro` with its own key, through the wrapper.

Log services that `ostack` reads on EDPM nodes:

- `nova-compute`

The wrapper itself still knows every service in the [protocol](#protocol-version-2)
table; the other services have no log file on an EDPM node and answer
`log not available`.

### Steps that apply on EDPM nodes

Run them as root on each EDPM compute node.

1. Install the wrapper exactly as in step 1.
2. Create the `ostack-ro` user exactly as in step 2. Do not add it to
   `wheel`, `root`, `libvirt`, `qemu` or any other admin group, and do not
   reuse `cloud-admin`.
3. Install the key in a root-owned file exactly as in step 3, with
   `restrict` and `from="<agent address>"` set to the address of the agent
   host (for example `from="192.0.2.10"`).
4. Enforce it in sshd with the `Match User ostack-ro` block from step 4.
   It is not verified whether the `sshd_config` that edpm-ansible writes has
   an `Include` line, so check first:

   ```sh
   grep -i '^Include' /etc/ssh/sshd_config
   ```

   Use a drop-in in `/etc/ssh/sshd_config.d/` only when this prints an
   `Include` line for that directory and that `Include` comes before any
   other `Match` block. Otherwise back up the file and add the `Match` block
   at the end of `/etc/ssh/sshd_config`, as in step 4. Then run
   `sshd -t && systemctl reload sshd` and the
   `sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10` check from step 4.
5. Grant read access to the `nova` log directory only. Give no ACL on the
   other directories under `/var/log/containers`:

   ```sh
   setfacl -m u:ostack-ro:x /var/log/containers
   setfacl -R -P -m u:ostack-ro:rX /var/log/containers/nova
   setfacl -R -P -d -m u:ostack-ro:rX /var/log/containers/nova
   ```

Step 6 does not apply: do not install the sudoers file from step 6 on EDPM
nodes, and skip step 7. On RHOSO, `ostack cp-health` reads the status of the
control plane and data plane custom resources through `oc`; it never calls
the wrapper `cp` checks. Without the sudoers file `cp pacemaker` and
`cp containers` only answer `check failed`. Check that `ostack-ro` has no
sudo rights with `sudo -l -U ostack-ro`.

### Data plane deployments may undo the setup

`sshd_config`, users, ssh key files and ACLs on EDPM nodes are managed by
edpm-ansible. The next `OpenStackDataPlaneDeployment` can overwrite or remove
the `Match` block, the `ostack-ro` user, the key file in
`/etc/ssh/authorized_keys/` and the log ACLs. After every
`OpenStackDataPlaneDeployment`, verify again on each EDPM node with
`sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10` (it must show the
wrapper as `forcecommand`) and `getfacl /var/log/containers/nova`, and redo
the missing steps.

A persistent route through the Ansible variables of the
`OpenStackDataPlaneNodeSet` may exist. That is a change to the cloud
configuration owned by the cloud owner; it is not verified, and this
document does not name any variable for it.

### Verify on EDPM nodes

The log path `/var/log/containers/nova/nova-compute.log` is not verified in a
lab on EDPM nodes. Check that it exists, as root on the node:

```sh
ls -l /var/log/containers/nova/nova-compute.log
```

From the agent host:

```sh
ssh -i <key> ostack-ro@<edpm-node> version              # ostack-node-wrapper 2
ssh -i <key> ostack-ro@<edpm-node> tail nova-compute 20
ssh -i <key> ostack-ro@<edpm-node> check uptime
ssh -i <key> ostack-ro@<edpm-node> 'cat /etc/passwd'    # must be rejected (exit 2)
```

Then, with the `config.yaml` above:

```sh
ostack node <edpm-node> uptime
ostack logs nova-compute --since 1h
```

## Protocol (version 2)

The SSH command string must be at most 256 characters, contain only
`[A-Za-z0-9._ -]`, use single spaces between words, no leading or trailing
space, no `..` and no word starting with `-`.

| Command | Action |
| --- | --- |
| `version` | prints `ostack-node-wrapper 2` |
| `list-services` | allowlisted service names, one per line |
| `tail <service> [N]` | last N lines of the service log; N defaults to 500, `1..5000`, no leading zeros; when the current file has fewer than N lines, the missing lines come from the end of `<file>.1` first, never more than N in total |
| `grep-req <service> <req-id>` | lines containing `req-<uuid>` (case-insensitive) from `<file>.1` then the current file, at most 2000 lines in total |
| `check <uptime\|df\|free>` | `uptime`, `df -hPl` (local file systems, 10 s timeout), `free -m` |
| `cp pacemaker` | `sudo -n crm_mon --one-shot --inactive`, 15 s timeout |
| `cp containers` | `sudo -n podman ps --all --format {{.Names}}\|{{.Status}}`, 15 s timeout |

`cp` checks print nothing on stdout when they fail; the tool's own stderr is
discarded, NUL bytes are removed from the output, and only the one-line
wrapper message is shown. The timeout sends SIGTERM after 15 s and SIGKILL
5 s later.

Services and log files. `tail` and `grep-req` read the current file and
`<file>.1` (plain), no compressed files (`.gz`) and no older rotations
(`.2`, ...). `tail` reads `<file>.1` only when the current file has fewer
than N lines: it prints the last `N - c` lines of `<file>.1` (c = lines of
the current file), then the current file, unchanged and without a file name
prefix; a `<file>.1` without a final newline gets one so its last line never
joins the first line of the current file. Symlinks are refused: a missing,
symlinked or unreadable current file is `log not available`; a `<file>.1`
that is missing, a symlink, not a regular file or unreadable is silently
ignored. Matches from `<file>.1` come first (oldest first), then the
current file; the current file has priority for the 2000-line limit:

| Service | File under `/var/log/containers` |
| --- | --- |
| `nova-api` | `nova/nova-api.log` |
| `nova-compute` | `nova/nova-compute.log` |
| `nova-conductor` | `nova/nova-conductor.log` |
| `nova-scheduler` | `nova/nova-scheduler.log` |
| `placement-api` | `placement/placement.log` |
| `neutron-server` | `neutron/server.log` |
| `keystone` | `keystone/keystone.log` |
| `glance-api` | `glance/api.log` |
| `cinder-api` | `cinder/cinder-api.log` |
| `cinder-scheduler` | `cinder/scheduler.log` |
| `cinder-volume` | `cinder/volume.log` |
| `libvirt` | `libvirt/virtqemud.log` |
| `ovn-controller` | `openvswitch/ovn-controller.log` |
| `ovn-metadata-agent` | `neutron/ovn-metadata-agent.log` |

`libvirt`, `ovn-controller` and `ovn-metadata-agent` are compute node logs
(RHOSP 17.1 runs the modular `virtqemud` daemon, not `libvirtd`). `libvirt`
and `ovn-controller` lines carry no request ids: `grep-req` is served for
them like for every service, but `ostack logs` refuses `--req-id` for them.
`ovn-metadata-agent` is a neutron agent logging through oslo.log, so its
lines carry request ids and `--req-id` works for it. Step 5 grants read
access to `libvirt/` and `openvswitch/` (and `neutron/` for
`ovn-metadata-agent`); on a node without those directories (a controller)
`libvirt` and `ovn-controller` answer `log not available`. The three paths
are not verified in a lab yet.

Exit codes: `0` success (also `grep-req` with no match, empty output), `1`
log not available, read failure or failed check, `2` request rejected. Error messages go to
stderr, are one line, and never repeat the caller's input or a file path.

Output is raw text (log lines, `crm_mon` and `podman ps` output): it is not
redacted and log output is capped only by line count, not by bytes. Treat it
as sensitive. The `ostack-agent` client (`platform/rhosp.py`) must always
pass it through `normalize` / redaction (and per-line truncation) before
showing it.

Not provided: `pcs status` (needs root or `hacluster` auth; `crm_mon` is used
instead), direct galera/rabbitmq queries such as `clustercheck` or
`rabbitmqctl` (need credentials or root; their state comes from the pacemaker
bundle status) and time filtering (done by the client).

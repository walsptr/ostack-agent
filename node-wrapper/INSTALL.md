# ostack-node-wrapper — installation (RHOSP 17.1 nodes)

`ostack-node-wrapper.sh` is an SSH `ForceCommand` wrapper. It gives the
`ostack-agent` host a small, fixed, read-only command set on overcloud nodes.
It never runs arbitrary commands: the requested command comes only from
`SSH_ORIGINAL_COMMAND`, is checked against a character allowlist, split into
plain words (no `eval`, no glob, no variable expansion) and dispatched to a
fixed table. Log files are resolved from a fixed service table, never from a
path sent by the caller. No root, no sudo.

Run every step below as root on each node. Examples use placeholders
(`192.0.2.10` is a documentation address); replace them with your values.

## 1. Install the wrapper

```sh
install -o root -g root -m 0755 ostack-node-wrapper.sh /usr/local/bin/ostack-node-wrapper
```

The file must be owned by root and not writable by anyone else.

## 2. Create the read-only user

```sh
useradd --system --create-home --home-dir /var/lib/ostack-ro --shell /bin/bash \
    --comment "ostack-agent read-only" ostack-ro
chown root:root /var/lib/ostack-ro
chmod 0755 /var/lib/ostack-ro
```

The login shell must be a real shell (`/bin/bash`), because sshd runs the
forced command through it. The account has no password and no sudo rights;
do not add it to `wheel`, `docker`, `root` or any admin group. The home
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

Add a `Match` block at the end of `/etc/ssh/sshd_config` (or a drop-in in
`/etc/ssh/sshd_config.d/` that is included before other `Match` blocks):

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
`BASH_FUNC_*` or `LOG_ROOT` to `AcceptEnv`. The `AcceptEnv LANG LC_*` line in
RHEL's `/etc/ssh/sshd_config.d/50-redhat.conf` is harmless: the wrapper sets
`LC_ALL=C` before any input check. The wrapper starts with `bash -p` (ignores
`BASH_ENV`, `SHELLOPTS` and exported functions), sets a fixed
`PATH=/usr/sbin:/usr/bin`, and its log root is a constant that cannot be
overridden from the environment.

Check and reload:

```sh
sshd -t && systemctl reload sshd
sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10 | grep -Ei 'forcecommand|authorizedkeysfile'
```

## 5. Grant read access to the logs with ACLs

TripleO containers write logs under `/var/log/containers`. Give `ostack-ro`
read access only to the service directories the wrapper knows, without
changing owners or modes. The default ACL makes new files (for example after
log rotation) readable too:

```sh
setfacl -m u:ostack-ro:x /var/log/containers
for d in nova placement neutron keystone glance cinder; do
    setfacl -R -m u:ostack-ro:rX "/var/log/containers/$d"
    setfacl -R -d -m u:ostack-ro:rX "/var/log/containers/$d"
done
```

`x` alone on `/var/log/containers` lets the user reach those directories
without listing the others. If logrotate recreates files with a mode that has
no group read bit, the ACL mask hides the entry; check with `getfacl` after
the first rotation. If SELinux denies the reads, check
`ausearch -m avc -ts recent`; do not disable SELinux.

## 6. Verify

From the agent host:

```sh
ssh -i <key> ostack-ro@<node> version          # ostack-node-wrapper 1
ssh -i <key> ostack-ro@<node> list-services
ssh -i <key> ostack-ro@<node> tail nova-compute 20
ssh -i <key> ostack-ro@<node> 'cat /etc/passwd' # must be rejected (exit 2)
ssh -t -i <key> ostack-ro@<node>                # must not give a shell
```

## Protocol (version 1)

The SSH command string must be at most 256 characters, contain only
`[A-Za-z0-9._ -]`, use single spaces between words, no leading or trailing
space, no `..` and no word starting with `-`.

| Command | Action |
| --- | --- |
| `version` | prints `ostack-node-wrapper 1` |
| `list-services` | allowlisted service names, one per line |
| `tail <service> [N]` | last N lines of the service log; N defaults to 500, `1..5000`, no leading zeros |
| `grep-req <service> <req-id>` | lines containing `req-<uuid>` (case-insensitive), at most 2000 lines |
| `check <uptime\|df\|free>` | `uptime`, `df -hPl` (local file systems, 10 s timeout), `free -m` |

Services and log files (current file only, no rotated or compressed files;
symlinks are refused):

| Service | File under `/var/log/containers` |
| --- | --- |
| `nova-api` | `nova/nova-api.log` |
| `nova-compute` | `nova/nova-compute.log` |
| `nova-conductor` | `nova/nova-conductor.log` |
| `nova-scheduler` | `nova/nova-scheduler.log` |
| `placement-api` | `placement/placement-api.log` |
| `neutron-server` | `neutron/server.log` |
| `keystone` | `keystone/keystone.log` |
| `glance-api` | `glance/api.log` |
| `cinder-api` | `cinder/cinder-api.log` |
| `cinder-scheduler` | `cinder/scheduler.log` |
| `cinder-volume` | `cinder/volume.log` |

Exit codes: `0` success (also `grep-req` with no match, empty output), `1`
log not available or read failure, `2` request rejected. Error messages go to
stderr, are one line, and never repeat the caller's input or a file path.

Output is raw log text: it is not redacted and is capped only by line count,
not by bytes. Treat it as sensitive. The `ostack-agent` client
(`platform/rhosp.py`) must always pass it through `normalize` (redaction and
per-line truncation) before showing it.

Out of scope for now: `pcs status`, `podman ps`, galera and rabbitmq checks
(they need root and a separate sudoers policy) and time filtering (done by
the client).

# OStack Agent

`ostack-agent` (OStack Agent) is a strictly read-only AI operations agent for
OpenStack. It helps operators analyze incidents, follow request IDs across
services, check control plane health and produce root cause analysis (RCA),
without ever changing the cloud. Target platforms: RHOSP 17.1, RHOSO 18 and
upstream kolla-ansible.

## Development

Requires Python 3.9 or newer.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
make check   # pytest, ruff check, ruff format --check, bandit
```

`make fmt` formats the code with ruff.

CI (`.github/workflows/ci.yml`, GitHub Actions) runs `make check` on every
push and pull request on Python 3.9 (`ubuntu-22.04`) and the latest stable
Python 3.13 (`ubuntu-latest`). The workflow has read-only repository
permissions and uses no secrets or cloud credentials.

## Setup (RHOSP 17.1)

The agent runs on the director (undercloud) or a bastion host that reaches
the overcloud public API and the overcloud nodes over ssh. Every step uses
placeholders (`example.com` names, `192.0.2.0/24` documentation addresses);
replace them with your values. Steps that create or change something in the
cloud are **human steps done by the operator**: `ostack` itself never creates,
changes or deletes anything.

### 1. Install on the director or bastion

The agent runs as its own dedicated OS user `ostack-agent`, never as
`stack` or any other account that can read the director credentials
(`overcloudrc`, `stackrc`, the `*-passwords.yaml` files, the `tripleo-admin`
ssh key). A human with sudo creates and hardens this user once with
`runtime/setup-runtime-user.sh`, run from a checkout of this repository
(the checkout itself can live anywhere, for example in the admin's home):

```sh
git clone <repo-url> ostack-agent-src
cd ostack-agent-src
sudo runtime/setup-runtime-user.sh
```

#### One command: `runtime/install.sh`

On a RHOSP director, `runtime/install.sh` runs the scripts of this setup in
a fixed order, as the `stack` user (it exits 2 for root, `ostack-agent` or
any other user):

```sh
source ~/overcloudrc
runtime/install.sh --agent-addr 192.0.2.10
# options (values are passed on as they are and never echoed):
runtime/install.sh --skip-nodes --skip-credential --skip-config
runtime/install.sh --agent-addr 192.0.2.10 --dedicated-user <project> --expires-in-days 7 \
    --inventory "$PWD/tripleo-ansible-inventory.yaml" --force \
    --claude-version stable          # or --claude-binary /absolute/path/to/claude
# offline Python packages (bundle of `make wheelhouse`, see Offline bundle):
runtime/install.sh --skip-nodes --wheelhouse /home/stack/ostack-agent-wheelhouse
```

| install.sh step | what runs | README step |
| --- | --- | --- |
| 1 runtime user | `sudo -n -- runtime/setup-runtime-user.sh` (`--claude-binary`/`--claude-version` passed on, then `--wheelhouse` passed on) | 1 |
| 2 node inventory | `ansible-inventory -i <inventory> --graph`: hosts of `Controller` and every `Compute*` group, then a y/N answer | 5 |
| 3 node wrapper | `ansible-playbook -i <inventory> node-wrapper/install.yml` per group: `--check --diff`, a y/N answer, the real run, then a second run that must report `changed=0` (nothing applied and no y/N when the check reports `changed=0` on every host) | 5 |
| 4 reader credential | `runtime/create-reader-credential.sh` (`--dedicated-user`, `--expires-in-days` passed on) | 2 |
| 5 agent config and ssh trust | `runtime/write-agent-config.sh` (`--inventory`, `--force`), then `runtime/write-agent-ssh-trust.sh` (`--inventory`) | 4 and 5 |
| 6 doctor | `ostack-agent doctor` as `ostack-agent` | 6 |
| 7 next steps | prints `ostack-agent login` and `ostack-agent` | 7 |

- Each step prints `== step N: <name> ==` (or `(skipped)`). The first
  failing step stops the run with `install: step N (<name>) failed` and
  the exit code of the child script or of `ansible-playbook` (1 or 2; any
  other code becomes 1).
- `--agent-addr IPV4` is required for steps 2-3: the IPv4 address of the
  agent host (dotted quad, no leading zeros), the only source address the
  nodes accept for the read-only ssh user (`ostack_agent_addr` of
  `install.yml`). A missing or invalid value stops with exit 2 before any
  step. `--skip-nodes` skips steps 2-3 (the node wrapper is already
  installed, for example on a rerun) and cannot be combined with
  `--agent-addr`.
- Step 2 takes the inventory from `--inventory` or else the only
  `~/overcloud-deploy/*/tripleo-ansible-inventory.yaml` (none or more than
  one: exit 1, use `--inventory`) and reads it once with
  `ansible-inventory -i <inventory> --graph`, which prints only group and
  host names (never `--list` or `--vars`: the inventory variables hold
  passwords). The target groups are `Controller` and every
  `Compute[A-Za-z0-9]*` group with hosts (as in `config.yaml`); custom
  controller roles such as `ControllerSriov` are not installed, see
  `node-wrapper/INSTALL.md`. The nodes are printed per group and only `y`
  or `yes` continues; anything else or end of input stops with exit 1
  (`cancelled`) before any playbook run.
- Step 3 runs, as the operator (never with sudo) and with stdin from
  `/dev/null`, `ansible-playbook -i <inventory> node-wrapper/install.yml
  -e ostack_target_group=<group> -e ostack_agent_addr=<addr> -e
  '{"ostack_skip_ssh_verify": true}'`: first with `--check --diff` for
  every group (output shown, then a summary of the `PLAY RECAP` lines),
  then a y/N answer (nothing is applied without `y`), the real run per
  group and a second run per group whose `PLAY RECAP` must show
  `changed=0` on every host, else exit 1 (`not idempotent`). On a rerun
  where the check of every group exits 0 and its `PLAY RECAP` shows only
  host lines with `changed=0` (the wrapper is already installed as it
  is), the summary is followed by `node wrapper: --check reported
  changed=0 on every host; nothing to apply`: no second y/N, no real run
  and no second run, and the install goes on to step 4. A group without a
  `PLAY RECAP` line, any other line after `PLAY RECAP`, or one host with
  `changed=` above 0 keeps the y/N and the real run. The
  playbook's own ssh check is skipped with `ostack_skip_ssh_verify`
  because the agent's `known_hosts` is only written in step 5; the doctor
  `nodes` check of step 6 sends the same wrapper `version` request to
  every node. `ansible-inventory` and `ansible-playbook` come from `PATH`
  and must be trusted like `sudo`; `node-wrapper/install.yml` (next to the
  `runtime` directory of `install.sh`) must be a regular file, not a
  symlink, and neither it nor its directory may be writable by group or
  other, else exit 1 before any step. Every `ansible-inventory`,
  `ansible-playbook` and `ansible` call of `install.sh`,
  `write-agent-config.sh` and `write-agent-ssh-trust.sh` runs with
  `LC_ALL=C.UTF-8` (ansible-core 2.14 and later needs a UTF-8 locale; the
  scripts themselves keep `LC_ALL=C`). When `ansible-inventory` fails,
  `install.sh` shows the Ansible error as it is; the two writer scripts
  show only the first `ERROR:` line of its stderr (control characters
  dropped, cut to 300 characters, anything after `pass`, `secret`,
  `token`, `transport_url`, `key` or `credential` replaced), never another
  line.
- When steps 2-3 or step 5 will run (they call Ansible), `install.sh`
  first checks that the `C.UTF-8` locale is available, after the user and
  child script checks and before step 1 (so before any `sudo` or host
  change): `LC_ALL=C.UTF-8 locale charmap` (`locale` from `PATH`, trusted
  like `sudo`; stdin from `/dev/null`, its output never shown) must print
  exactly `UTF-8` and exit 0. Otherwise the run stops with exit 1 and
  `install: the C.UTF-8 locale is not available (Ansible needs a UTF-8
  locale); install glibc-minimal-langpack or glibc-langpack-en and run
  again` (or `command not found in PATH: locale`): install one of those
  packages (`sudo dnf install glibc-minimal-langpack`) and run
  `install.sh` again. With both `--skip-nodes` and `--skip-config` the
  check is not run.
- The child scripts are taken only from the directory of `install.sh`
  itself (symlinks of `install.sh` resolved), never from `PATH`; each must
  be a regular executable file (not a symlink), and neither it nor that
  directory may be writable by group or other, else exit 1 before any step.
- Step 4 needs `OS_AUTH_URL`: `install.sh` never reads `overcloudrc`, so
  `source ~/overcloudrc` first. Without it the run stops at step 4 with
  exit 1 (step 1 is already done). `--skip-credential` skips step 4, for
  example on a rerun, as `create-reader-credential.sh` stops when the
  credential already exists; it cannot be combined with `--dedicated-user`
  or `--expires-in-days`.
- `--wheelhouse DIR` is passed to `setup-runtime-user.sh` in step 1 (after
  `--claude-binary`/`--claude-version`), which installs the Python packages
  from that offline bundle (see [Offline bundle](#offline-bundle-make-wheelhouse)).
  `install.sh` only requires an absolute path (else exit 2 before any
  step); `setup-runtime-user.sh` checks the bundle, and a refused bundle
  stops the run at step 1. Step 1 is never skipped, so `--wheelhouse`
  combines with every `--skip-*` option.
- `--skip-config` skips step 5 (`config.yaml` and the node host keys); it
  cannot be combined with `--force`. `--inventory` (an absolute path to a
  readable regular file owned by `stack`) is used by steps 2-3 and 5, so
  it is refused only together with both `--skip-nodes` and `--skip-config`.
- Steps 2 and 3 each ask y/N on stdin (step 3 only when its check reports
  a change); the y/N confirmations of step 5
  stay with its two scripts (the terminal is passed on to them);
  `install.sh` has no option to skip any of them. Steps 1 and 4 and every
  Ansible command run with stdin from `/dev/null`.
- Step 6 runs `sudo -n /usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i
  HOME=<home of ostack-agent> PATH=/usr/bin:/bin LANG=C.UTF-8
  ~ostack-agent/venv/bin/ostack-agent doctor`, so no `OS_*`,
  `OSTACK_AGENT_SESSION` or `CLAUDECODE` variable of the operator reaches
  it. Any exit code other than 0 stops with `install: doctor reported FAIL`
  (exit 1).
- Root is used only for `setup-runtime-user.sh` and the doctor `runuser`
  above (`sudo -n`: the TripleO default sudo rule of `stack` is enough).

The sections below describe each script and remain the reference for the
manual steps.

What `setup-runtime-user.sh` does:

- Creates the user `ostack-agent` with its own group, no sudo rules and no
  supplementary groups. If the user already exists with `wheel` or another
  supplementary group, uid 0, a home other than `/home/ostack-agent`, or a
  sudoers entry, it stops with exit code 1 and changes nothing about it
  (it never revokes anything itself).
- Home `/home/ostack-agent` with mode `0700`; `~/.ssh` and
  `~/.config/openstack` with mode `0700`.
- Deploy copy `~/ostack-agent`: only the code, skills, runtime profile and
  examples (no tests, docs, `.git` or development settings), plus
  `src/ostack_agent/BUILD_COMMIT` with the commit of the checkout when it
  can be read from `.git` without running `git` (see
  [`ostack-agent --version`](#ostack-agent---version)).
- Virtualenv `~/venv` (Python 3.9, RHEL 9 `python3 -m venv`) with the deploy
  copy installed by `pip install .` (by default as `.[osc,tui]`, see below), which provides the commands
  `ostack-agent` (the agent application) and `ostack` (the read-only tool). pip needs access to a package index,
  or an offline bundle with `--wheelhouse DIR` (see [Offline bundle](#offline-bundle-make-wheelhouse)).
  The optional extras `[osc]` (python-openstackclient and its plugins
  osc-placement, python-octaviaclient and python-heatclient, run in-process
  behind the read-only HTTP guard for the `os` reads) and `[tui]` (prompt_toolkit, full-screen chat) are installed by default in
  the same pip command. Run `sudo runtime/setup-runtime-user.sh --no-extras`
  to install the package without them (for example when the package index
  has no python-openstackclient; the `os` reads can then use `openstack_cli`
  in `config.yaml`, see [`openstack_cli` and the `[osc]`
  extra](#openstack_cli-and-the-osc-extra)). If pip fails, the partial venv
  is removed and the script exits 1 with a hint to rerun with `--no-extras`.
  An existing `~/venv` is never modified; the script prints the manual pip
  command to add the extras as `ostack-agent` only when the `[osc,tui]`
  extras are not all installed (a read-only presence check of their
  distributions as `ostack-agent`; when it passes it prints `extras
  [osc,tui] already installed`, and when the check cannot run the hint is
  printed).
- Dedicated ssh key `~/.ssh/id_ed25519_ostack_ro`; only its public key is
  printed, for the `ostack-ro` user on the nodes (step 5).
- Public key copy for Ansible: the public key is read as `ostack-agent`,
  checked to be one `ssh-ed25519` key line, and then root writes a copy to
  `/var/lib/ostack-agent/ostack-ro.pub` (directory `root:root 0755`, file
  `root:root 0644`, written with a temporary file and an atomic rename;
  rewritten only when the content differs, else reported `unchanged`). That
  path is the default public key of `node-wrapper/install.yml`, so `stack`
  needs no access to the home of `ostack-agent` and nobody copies the key by
  hand. A missing public key is skipped and an invalid one stops the script
  (exit 1), in both cases without writing the copy; a symlinked,
  non-directory or non-root-owned `/var/lib/ostack-agent` also stops it.
- Claude CLI (only needed by the `claude-code` provider) at the fixed path
  `~/.local/bin/claude`, the default location of the official installer.
  An existing one (file or symlink) is never overwritten and never run (it
  is controlled by `ostack-agent`), and no network access is made for it:
  the script prints `exists; skipped` and `version not checked`.

  **Online (default).** When it is missing and `--claude-binary` is not
  given, the script installs it with the official native installer of the
  Claude CLI (the fixed HTTPS URL `CLAUDE_INSTALLER_URL` in the script, the
  one documented by the vendor, never taken from an argument or the
  environment), every step as `ostack-agent`:

  1. one short HTTPS request to that URL checks connectivity
     (`curl --proto =https`, 20 s limit);
  2. the installer is downloaded to a new temporary file of `ostack-agent`
     in `~/.local` (HTTPS only, also on redirects, at most 3 redirects,
     `--fail`, 60 s limit, at most 1 MiB; an empty, oversized or
     non-script download is removed and the script exits 1);
  3. that file is run with `bash` as a file (never `curl | bash`, never on
     stdin) in a new session without a terminal (`setsid`), stdin
     `/dev/null`, its output dropped, at most 900 s, with the channel or
     version chosen by `--claude-version` (`stable` by default):

     ```sh
     sudo runtime/setup-runtime-user.sh                          # stable channel
     sudo runtime/setup-runtime-user.sh --claude-version latest
     sudo runtime/setup-runtime-user.sh --claude-version 2.1.14   # pin X.Y.Z
     ```

  4. `~/.local/bin/claude` must exist afterwards; its version is printed and
     the temporary file is removed.

  Root never runs or opens the downloaded file. The installer is expected
  to verify the checksum of the binary it downloads (to be confirmed in the
  lab). `--claude-version` accepts only
  `stable`, `latest` or a plain `X.Y.Z`, at most once, and cannot be
  combined with `--claude-binary`; anything else exits 2 with a fixed
  message (the value is never echoed). When the host has no HTTPS access to
  the installer, the script stops with exit 1 and a fixed message that
  points to the offline option below or to running the online install on a
  bastion or host with internet access; no temporary file is left, and the
  steps before it (user, deploy copy, venv, key, public key copy) are done,
  so a rerun is safe. A failed or timed-out installer, or a missing
  `~/.local/bin/claude` after it, also exits 1 with the temporary file
  removed. The script passes no proxy settings to the installer.

  **Offline.** On a host without internet access, install it from a copy
  of the Claude CLI binary instead:

  ```sh
  sudo runtime/setup-runtime-user.sh --claude-binary /absolute/path/to/claude
  ```

  The file must be an absolute path to a regular, executable, non-symlink
  file of at most 1 GiB, owned by root or by the user who ran `sudo`
  (`SUDO_UID`) and not writable by group or others; otherwise the script
  exits 1 before any change (a missing or repeated value exits 2), and it
  never echoes the path. Root only reads the file and streams it to
  `ostack-agent`, which writes a temporary file in `~/.local/bin`, sets mode
  `0755` and hard-links it to `~/.local/bin/claude` (`ln -T`, which fails
  instead of overwriting a CLI that appeared meanwhile); on failure the
  temporary file is removed. This path makes no network access.

  A symlinked `~/.local` or `~/.local/bin` stops the script (exit 1) on both
  paths. Only the CLI just installed is run, once, with `claude --version`
  as `ostack-agent` in a new session without a terminal (`setsid`, stdin
  `/dev/null`, 30 s timeout); its version is printed only as a plain
  `X.Y.Z` (`provider CLI: installed (version X.Y.Z)`, else
  `version unknown`); the raw output of the installer, `curl` or the CLI is
  never shown. Updates are not done by this script (auto-update of the CLI
  is disabled at launch with `DISABLE_AUTOUPDATER=1`).
- `~/.config/openstack/clouds.yaml`: the script never creates, reads or
  prints its content; the operator fills it (step 3). When the file exists
  it must be a regular file owned by `ostack-agent` (else exit 1; the script
  never changes its ownership), and the script sets its mode to `600`.
- Final check: `ostack-agent` must not be able to read the TripleO secrets
  of `stack` (`overcloudrc`, `stackrc`, the `stack` ssh key, the passwords
  files). Otherwise it prints `FAIL` and exits 1; it never changes
  permissions under `/home/stack`.

Everything inside the home is created by `ostack-agent` itself, and no sudo
rule or extra group is ever added. The script is safe to run again: existing
items (user, deploy copy, venv, key, Claude CLI, `clouds.yaml`) are kept, never
overwritten, so a rerun does not upgrade the deploy copy or the venv (see
[Upgrade](#upgrade-setup-runtime-usersh---upgrade) below). Exit
codes: `0` ok, `1` stopped for safety or final check failed, `2` usage error
or not run as root.

No root and no system packages are needed to run the agent: only this
one-time setup runs with sudo. In the rest of this setup, `~` on the agent
host means the home of `ostack-agent` (`/home/ostack-agent`), and every step
on the agent host runs as that user (an admin opens a shell with
`sudo runuser -l ostack-agent`).

TripleO note: on the director the default sudoers rule for `stack` only
allows `(root)`, so `sudo -u`/`sudo -iu` to `ostack-agent` asks for a
password. That is why this README uses `sudo runuser` (sudo to root, then
`runuser` to `ostack-agent`); do not add a sudoers rule for it. The admin
never needs one; the example rules in
[Operator access without a shell as `ostack-agent`](#operator-access-without-a-shell-as-ostack-agent)
are only for a group of operators without root.

#### Upgrade: `setup-runtime-user.sh --upgrade`

To move an existing installation to a newer checkout of this repository,
update the checkout and run:

```sh
sudo runtime/setup-runtime-user.sh --upgrade
sudo runtime/setup-runtime-user.sh --upgrade --no-extras   # without [osc,tui]
sudo runtime/setup-runtime-user.sh --upgrade --claude-version 2.1.7   # also the Claude CLI
sudo runtime/setup-runtime-user.sh --upgrade --claude-binary /root/claude   # Claude CLI offline
```

The user `ostack-agent` must already exist; otherwise the script exits 1
with `run without --upgrade first` and changes nothing (no `useradd`). The
same sudoers and user checks as a first run apply (uid 0, `wheel`,
supplementary groups, home). `--upgrade` may be given once. With
`--upgrade`, `--claude-version` accepts only an exact version `X.Y.Z`;
`stable`, `latest` or anything else exits 2 before any change, without
echoing the value. `--claude-binary` and `--claude-version` cannot be
combined (exit 2 before any change).

What is updated, every step as `ostack-agent` (root only reads the
checkout):

- Deploy copy `~/ostack-agent`: the same items as a first run are extracted
  into a new temporary directory of `ostack-agent` in its home, then the
  current copy is renamed to `~/ostack-agent.previous` and the new one
  renamed into place (`mv -T`; no file is written over an old one). A
  symlink at `~/ostack-agent`, or an `~/ostack-agent.previous` left by an
  earlier upgrade, stops the script (exit 1) without any change. When the
  extraction fails the temporary directory is removed and the old copy
  stays as it was. When the commit of the checkout is known, the build
  commit is written into the temporary directory before the swap (see
  [`ostack-agent --version`](#ostack-agent---version)); a failed write also
  removes the temporary directory and keeps the old copy (exit 1).
- Virtualenv `~/venv`: the package is reinstalled from the new deploy copy
  even when its version did not change (`pip install --upgrade` of
  `~/ostack-agent[osc,tui]`, then `pip install --force-reinstall --no-deps`
  of the package alone; without the extras with `--no-extras`). A missing
  venv is created as in a first run. The previous deploy copy is removed
  only after pip succeeds; when pip fails the script exits 1 and keeps it
  in `~/ostack-agent.previous` (check it, remove it as `ostack-agent`, then
  rerun `--upgrade`).
- Claude CLI `~/.local/bin/claude`, only with `--claude-version X.Y.Z`,
  after the deploy copy and the venv were upgraded: the same checks of
  `~/.local` and `~/.local/bin` (a symlink or non-directory stops with exit
  1 before any download) and the same official installer run as the online
  install of a first run (the fixed `CLAUDE_INSTALLER_URL` downloaded as
  `ostack-agent` to a temporary file, run with `bash` and the version as
  its argument, never piped into a shell; root never opens it; the
  temporary file is always removed; its output is never shown). Then the
  new CLI is run once (`claude --version` as `ostack-agent`) and must
  report exactly the requested version: `provider CLI: upgraded (version
  X.Y.Z)`. No internet, a failed download or installer, a missing CLI or
  another or unreadable version exits 1 with a fixed message that ends with
  `provider CLI not upgraded (the upgraded deploy copy and venv are kept;
  ...)`; rerun `--upgrade --claude-version X.Y.Z` to retry.
- Claude CLI `~/.local/bin/claude` offline, only with `--claude-binary
  PATH` (for a host without internet; copy the new `claude` file there
  first). The file gets the same checks as the offline install of a first
  run (absolute path, regular file, not a symlink, executable, at most 1
  GiB, owned by root or the invoking user, not writable by group or
  others) before any host change; a failed check exits 1 with `nothing was
  changed` and the deploy copy and venv are not touched. After the deploy
  copy and the venv were upgraded: the same checks of `~/.local` and
  `~/.local/bin`, then root only reads the file and streams it to a new
  temporary file of `ostack-agent` in `~/.local/bin` (device, inode and size
  checked again, `chmod 0755`). That temporary file is run once as
  `ostack-agent` (`--version`, new session without terminal, stdin
  `/dev/null`, output never shown) and must report an `X.Y.Z` version; only
  then it is renamed over `~/.local/bin/claude` (`mv -T`, atomic: a symlink
  left by the official installer is replaced as a link and its target is
  not followed; a directory is never replaced): `provider CLI: upgraded
  (version X.Y.Z, from --claude-binary)`. A missing CLI is installed the
  same way. The old CLI is never run, no network access is made (no `curl`,
  no official installer) and no copy of the old CLI is kept. Any failure
  (temporary file, copy or size, `chmod`, no or unreadable version, a
  directory at `~/.local/bin/claude`, the rename) removes the temporary file,
  leaves the old CLI exactly as it was and exits 1 with a fixed message
  ending with `provider CLI not upgraded (...; rerun --upgrade
  --claude-binary PATH to retry)`.
- The final check of the `/home/stack` secrets still runs (`FAIL` → exit 1).
- Last, only after every step above and the `/home/stack` check passed, the
  script runs `ostack-agent doctor` of the upgraded venv once, as
  `ostack-agent` (root never runs `ostack-agent` itself), with a clean
  environment (only `HOME`, `PATH` and `LC_ALL`; no `OS_*`,
  `OSTACK_AGENT_SESSION`, `CLAUDECODE` or `SUDO_*`), the fixed command
  `/usr/bin/setsid -w /usr/bin/timeout -k 5 300 ~/venv/bin/ostack-agent
  doctor` (no option, no `--json`), stdin `/dev/null` and a time limit of
  300 seconds. Its PASS/WARN/FAIL lines are shown as they are (through a
  pipe, never your terminal; not parsed, only printable ASCII kept). Doctor
  exit 0: `upgrade: ostack-agent doctor passed` and exit 0. Doctor exit 1
  (a `FAIL`): exit 1 with `upgrade done, but ostack-agent doctor reported
  FAIL (see above); fix it, then run 'ostack-agent doctor' as ostack-agent
  (the upgrade is not rolled back)`. Any other result (time limit, missing
  command, ...): exit 1 with `upgrade done, but ostack-agent doctor did not
  complete (time limit or missing command); run 'ostack-agent doctor' as
  ostack-agent (the upgrade is not rolled back)`. In both cases the upgrade
  is kept, never rolled back. A first run (without `--upgrade`) never runs
  doctor: there is no `config.yaml` yet.

What `--upgrade` never touches: `~/.config/ostack-agent/` (`config.yaml`,
provider token), `~/.config/openstack/clouds.yaml` (neither read nor
`chmod`), `~/.ssh/` (keys, `known_hosts`, `config`; no `ssh-keygen`), the
public key copy `/var/lib/ostack-agent/ostack-ro.pub`, the Claude CLI
`~/.local/bin/claude` (unless `--claude-version X.Y.Z` or `--claude-binary
PATH` is given; without them the script neither runs nor downloads the CLI,
only `ostack-agent doctor` at the end checks its version as `ostack-agent`)
and the audit log in `~/.local/state/ostack-agent/`. `ostack-agent doctor`
itself is read-only.

#### Remove: `runtime/remove-runtime-user.sh`

To take the agent off the director or bastion again, follow these steps in
this order:

1. Revoke the reader credential, run as the `stack` user (the user that
   created it), with the same mode as the create run:

   ```sh
   runtime/create-reader-credential.sh --revoke
   runtime/create-reader-credential.sh --revoke --dedicated-user <project>   # dedicated mode
   ```

   This must come before the OS user is removed: `--revoke` also removes the
   `overcloud-reader` entry from the agent's `clouds.yaml`, which it writes
   as `ostack-agent` (see
   [Create it with the script](#create-it-with-the-script-primary-way)).
2. Optional, dedicated mode only: delete the Keystone user `ostack-agent`
   and its `reader` role assignment by hand, as the operator, with the
   manual reference commands under `--dedicated-user PROJECT` in
   [Create it with the script](#create-it-with-the-script-primary-way)
   (`--revoke` never deletes the Keystone user).
3. On the nodes: run `node-wrapper/uninstall.yml` as described in
   [node-wrapper/INSTALL.md, Remove](node-wrapper/INSTALL.md#remove). Read
   its note on log ACL entries of `ostack-ro` that must be removed by hand
   before `uninstall.yml` runs.
4. As root on the agent host, remove the OS user and type `ostack-agent`
   when asked:

   ```sh
   sudo runtime/remove-runtime-user.sh
   ```

The script takes no option except `-h`/`--help`; the user name and every
path are fixed in the script, and no option skips the confirmation. Before
any change it checks, and stops with exit 1 and `nothing was changed` when
one check fails:

- the passwd entry of `ostack-agent`, when the user exists, has a uid of at
  least `1000` (never `0`, never a system user) and the home
  `/home/ostack-agent`, which must not be a symlink;
- no process runs as `ostack-agent` (end its sessions first);
- `/var/lib/ostack-agent`, when present, is a root-owned directory (not a
  symlink) that holds nothing but the regular file `ostack-ro.pub`.

When the user exists, it also looks at the two fixed temporary directories
of the Claude CLI: `/tmp/claude-<uid>` (the uid of the checked passwd
entry) and `/tmp/cc-socks`. A directory that is not a symlink and is owned
by that uid is listed under what it removes. A symlink, anything that is not
a directory or a directory owned by another uid is never removed: the
summary names it as `not removed (not owned by ostack-agent / not a
directory): <path>` and the script goes on. They are removed so that a new
`ostack-agent` user that gets the same uid later does not inherit them.
When the user no longer exists, `/tmp` is never touched.

When neither the user nor `/var/lib/ostack-agent` exists, it prints
`nothing to remove` and exits 0 without asking. Otherwise it prints what it
removes and what it does not touch, then asks `Type ostack-agent to confirm:`
and reads one line from stdin. Only exactly `ostack-agent` confirms; any
other answer or EOF stops with exit 1 and `not confirmed; nothing was
changed`. The answer is never echoed.

It then runs `userdel --remove -- ostack-agent` (never `--force`) and, unless
`userdel` failed, removes each listed `/tmp` directory, then runs `rm -f`
of `/var/lib/ostack-agent/ostack-ro.pub` and `rmdir` of
`/var/lib/ostack-agent`; when the user no longer exists, only
`/var/lib/ostack-agent` is removed. Right before a `/tmp` directory is
removed it is checked again (a directory, not a symlink, owned by the same
uid) and then removed with `rm -rf --one-file-system -- <path>`, which never
follows a symlink inside it. It never runs a recursive `rm` except for those
two fixed `/tmp` directories. If a `/tmp` directory changed after the checks
(`<path> changed after the checks and was not removed; check it manually`)
or cannot be removed (`cannot remove <path>; remove it manually`), the
script exits 1 and keeps `/var/lib/ostack-agent`. If `userdel` fails or is
incomplete (for example the user is gone but not its home), the script exits
1 and keeps `/var/lib/ostack-agent` and the `/tmp` directories; check the
user and `/home/ostack-agent` by hand.

What it removes: the OS user `ostack-agent` and its private group, its whole
home `/home/ostack-agent` (deploy copy, venv, `config.yaml`, provider
token, `clouds.yaml`, ssh keys, Claude CLI and audit log), its mail spool
`/var/spool/mail/ostack-agent`, the Claude CLI directories
`/tmp/claude-<uid>` and `/tmp/cc-socks` when owned by its uid, and
`/var/lib/ostack-agent` (the published public key). What it does not touch: the Keystone user and application
credential of the agent (steps 1 and 2), the nodes (step 3) and
`/home/stack`.

The audit log `~/.local/state/ostack-agent/` is removed with the home: copy
it first if you need to keep it. If the user no longer exists but
`/home/ostack-agent` is still there, the script does not touch that
directory; check it and remove it by hand.

Exit codes: `0` removed or nothing to remove, `1` stopped for safety, not
confirmed or a removal step failed, `2` usage error or not run as root.

#### Offline bundle: `make wheelhouse`

When the runtime host has no access to PyPI, build a bundle of the Python
dependencies ("wheelhouse") on a workstation with network access, as a
normal user (the script exits 1 when run as root):

```sh
make wheelhouse                      # = runtime/build-wheelhouse.sh
runtime/build-wheelhouse.sh --output DIR   # another, new directory
```

The bundle targets the RHEL 9 runtime host: CPython 3.9 on x86_64 (glibc
2.34), wheels only (`pip download --only-binary=:all:` with
`--implementation cp --python-version 3.9 --abi cp39` and the manylinux
x86_64 platform tags up to `manylinux_2_34`; no sdist is ever built). It
holds the dependencies of `ostack-agent` with the `osc` and `tui` extras
(not `dev`) plus `setuptools` and `wheel`, which a later offline install
of the deploy copy needs to build it. The project itself is not in the
bundle: the deploy copy is still built from the checkout. The script uses
`.venv/bin/python` of the checkout when present, otherwise
`/usr/bin/python3`; pip settings such as `PIP_INDEX_URL` (a mirror) still
apply.

pip reads the project from a temporary copy, never from the checkout: the
script copies `pyproject.toml`, `README.md` and `src/` into a new staging
directory under `/tmp` (`mktemp -d`, mode 0700, never inside the
repository; `TMPDIR` is not used) and downloads `<staging>[osc,tui]`, so the
build metadata pip prepares (`src/ostack_agent.egg-info/`, `build/`) stays
in that copy. The staging directory is removed on every exit (success,
failure, Ctrl-C or another signal); if that removal fails the script prints
one warning line and keeps its exit code. A `src/ostack_agent.egg-info/`
left in a checkout by an earlier version of the script is not removed
automatically: delete it once by hand (`rm -rf src/ostack_agent.egg-info`).

The output directory (default `wheelhouse/` in the repository, ignored by
git) must not exist yet: a bundle is never overwritten or merged, so remove
an old one first. It is created with mode 0755. When pip fails, or the
bundle lacks a wheel of `openstacksdk`, `PyYAML`, `typer`, `setuptools` or
`wheel`, the new directory is removed and the script exits 1. On success
it writes `SHA256SUMS` (`sha256sum` format, one line per `*.whl` in name
order) and prints the number of wheels and the path.

Copy the directory to the runtime host and verify it there (the target
`ostack-agent-wheelhouse` must not exist yet, otherwise `scp -r` nests the
bundle one level deeper):

```sh
scp -r wheelhouse admin@director:ostack-agent-wheelhouse
cd ostack-agent-wheelhouse && sha256sum -c SHA256SUMS
```

Exit codes of `build-wheelhouse.sh`: `0` bundle written, `1` refused
(root, existing output) or failed, `2` usage error.

Then install from the bundle on the runtime host, without PyPI access,
with `--wheelhouse` on the first run or on an upgrade (it combines with
`--no-extras`, `--claude-version` and `--claude-binary`):

```sh
sudo runtime/setup-runtime-user.sh --wheelhouse /home/stack/ostack-agent-wheelhouse
sudo runtime/setup-runtime-user.sh --upgrade \
    --wheelhouse /home/stack/ostack-agent-wheelhouse
```

`runtime/install.sh --wheelhouse DIR` passes the option on to step 1 the
same way (see [One command](#one-command-runtimeinstallsh)).

The directory must be given as an absolute path, must not be a symlink,
and must be owned by root or by the user who runs `sudo` and not writable
by group or others; the same owner and mode rules apply to its
`SHA256SUMS` (at most 1 MiB, 1 to 1000 lines `<sha256>  <name>.whl`, no
name twice). The path must be canonical (`realpath -e` gives the same
path: no symlink component, `.`, `..`, `//` or trailing `/`), and every
parent directory from `/` down must be owned by root or by the user who
runs `sudo` and not writable by group or others; a sticky directory such as
`/tmp` (mode 1777) is allowed. Otherwise the script stops with "a parent
directory of --wheelhouse is not owned by root or the invoking user", so
another user cannot swap the bundle between the checks and the copy (a
bundle in `/home/stack` is fine; one in a shared group-writable directory
is not). Every wheel it names must be a regular file in the directory,
and wheels of `openstacksdk`, `PyYAML`, `typer`, `setuptools` and `wheel`
must be among them. Otherwise the script exits 1 before any change, without
printing the path. `ostack-agent` cannot read the home of `stack`, so root
only reads the bundle and copies `SHA256SUMS` and the wheels it names (no
other file) into a new temporary directory of `ostack-agent` in its home;
`ostack-agent` verifies that copy with `sha256sum -c --strict` before any
pip, and every pip command then gets `--no-index --find-links` with that
copy. The script prints `wheelhouse: <N> wheels verified`. The copy is
always removed, after pip and on any later failure. A first run that keeps
an existing venv runs no pip and does not use the bundle. A failed copy or
check stops before pip (an upgrade keeps the old deploy copy); when pip
fails, rebuild the bundle with `make wheelhouse` from the same checkout as
the one you run the script from. The Claude CLI is not in the bundle; use
`--claude-binary` for an offline install.

### 2. Reader application credential (operator, human step)

The operator creates one application credential for the agent, with the
`reader` role only. Be clear about what this does and does not protect:

- On RHOSP 17.1 with the default policies (`[oslo_policy]
  enforce_new_defaults=False`), write operations by a token that holds only
  the `reader` role are **not blocked on the server side** in nova, neutron
  and cinder: a lab test showed that `reader` passes the policy checks for
  server create and stop, neutron `create_port` and cinder `volume:create`.
  Only the Keystone write that was tested (`identity:create_user`, `POST
  /v3/users`) was refused with `403`. Evidence:
  `docs/lab-tests/2026-11-29-rhosp17.1.md`.
- Access rules are only enforced by a service whose keystonemiddleware has
  `[keystone_authtoken] service_type` set. On a default RHOSP 17.1
  deployment it is unset on every service, so a credential with access
  rules gets `401` on every API call (keystonemiddleware fails closed), and
  the agent cannot work at all.

On a default RHOSP 17.1 cloud the read-only guarantee therefore comes from
the agent side, not from the cloud; see
[Server-side read-only on RHOSP 17.1 (cloud owner)](#server-side-read-only-on-rhosp-171-cloud-owner)
for the layers and for the options the cloud owner has to add a server-side
layer.

The primary way to create the credential is the script
`runtime/create-reader-credential.sh` (see
[Create it with the script](#create-it-with-the-script-primary-way) below);
it supports both paths. The `openstack` commands shown under each path are
the manual reference. Choose one of two paths:

**(a) With access rules**, only if the cloud owner has set
`[keystone_authtoken] service_type` on nova, neutron and cinder (option (a)
of the cloud owner section) and verified it in a lab. The GET-only rules in
[`access-rules.example.yaml`](access-rules.example.yaml) then limit the
credential, on those services, to the exact `GET` paths that `ostack` uses
(servers, instance actions, hypervisors, compute services, quotas, network
agents, ports, volumes, one image and one project by ID, and the
credential's own expiry); requests with another method or path are refused
by those services only. The file is plain JSON (valid YAML too), because
`openstack application credential create --access-rules` reads JSON. Each
rule's `service` must equal the `service_type` that keystonemiddleware uses
on that API. The example uses `compute`, `network` and `volumev3`; for
Cinder this may instead be `volume` or `block-storage` on your cloud, so
adjust `volumev3` if volume commands are refused. The `image` rule (`GET
/v2/images/*`, image names in the server detail view) is enforced only
when Glance sets `service_type` too. The `identity` rules (`GET
/v3/projects/*` plus the `/v3` version document, project names) are not
lab-verified: whether Keystone applies access rules to its own API depends on
the release. If either lookup is refused, the server detail view shows the
image ID and `project_name: -`; nothing else breaks. The `identity` rule
`GET /v3/users/*/application_credentials/*` (one application credential by
ID, for `ostack info credential`) has the same caveat; a credential created
before this rule was added does not have it (access rules cannot be changed),
so on a cloud that enforces them `ostack info credential` fails until the
credential is rotated. Keystone
`[access_rules_config]` must also accept the rules.

Manual reference command for path (a) (the script does the same with
`--access-rules`):

```sh
openstack application credential create ostack-agent-reader \
    --role reader \
    --access-rules access-rules.example.yaml \
    --expiration "$(date -u -d '+2 days' +%Y-%m-%dT%H:%M:%S)" \
    --description "ostack-agent read-only"
```

**(b) Without access rules** (this is how the RHOSP 17.1 lab test ran).
Warning: the server then restricts this credential by policy only, and on
default RHOSP 17.1 policies that does not stop writes in nova, neutron and
cinder. Any write the credential is able to make is prevented only by the
agent-side layers.

Manual reference command for path (b) (the script's default mode):

```sh
openstack application credential create ostack-agent-reader \
    --role reader \
    --expiration "$(date -u -d '+2 days' +%Y-%m-%dT%H:%M:%S)" \
    --description "ostack-agent read-only"
```

#### Create it with the script (primary way)

`runtime/create-reader-credential.sh` creates the credential and writes the
`overcloud-reader` entry of the agent's `clouds.yaml` (step 3) in one go,
without the secret ever reaching the operator's terminal. Run it on the
director as the operator user `stack` (never as root or `ostack-agent`),
from a checkout of this repository that `stack` can read (`ostack-agent-src`;
the step 1 checkout may live where `stack` cannot read it, so clone it again
as that user if needed), after loading the admin credentials:

```sh
cd ostack-agent-src
source ~/overcloudrc
# path (b), default expiry of 2 days
runtime/create-reader-credential.sh
# shorter or longer expiry: N days, 1 to 30
runtime/create-reader-credential.sh --expires-in-days 1
# path (a) only: GET-only access rules, absolute path to the file
runtime/create-reader-credential.sh --access-rules "$PWD/access-rules.example.yaml"
# the credential belongs to a dedicated Keystone user (see below)
runtime/create-reader-credential.sh --dedicated-user <project>
# admin credential of that user: Keystone does not limit it
# (read the risks under --role admin below first)
runtime/create-reader-credential.sh --role admin --accept-admin-risk --dedicated-user <project>
# revoke: delete the credential and remove the clouds.yaml entry
runtime/create-reader-credential.sh --revoke
runtime/create-reader-credential.sh --revoke --dedicated-user <project>
```

`--expires-in-days` and `--access-rules` can be combined with each other and
with `--dedicated-user`; `--revoke` takes only `--dedicated-user`.
`--role reader|admin` (default `reader`) and `--accept-admin-risk` are for
create only: `--role admin` needs both `--accept-admin-risk` and
`--dedicated-user`, and `--accept-admin-risk` needs `--role admin` (else
exit 2 before anything runs).
`runtime/create-reader-credential.sh --help` prints the usage.

Prerequisites (checked before anything is created):

- It refuses to run as root or as `ostack-agent` (exit 2), so run it as
  the `stack` user. `OS_AUTH_URL` must be set (`source ~/overcloudrc`, else exit 2);
  `OS_REGION_NAME` (optional) and `OS_INTERFACE` (`public`, `internal` or
  `admin`; default `public`) are copied into the cloud entry.
- The OS user `ostack-agent`, its `~/.config/openstack` directory (a real
  directory, not a symlink) and its virtualenv `~/venv` from step 1 must
  exist (else exit 1).
- `stack` must be able to run `sudo -n runuser -u ostack-agent` without a
  password prompt (the script calls `sudo -n /usr/sbin/runuser -u
  ostack-agent -- ...`). That needs only a root sudo rule, which the TripleO
  default sudoers for `stack` (`(root) NOPASSWD: ALL`) already gives; no rule
  to run as `ostack-agent` is needed. The secret is written through that
  call.
- `openstack`, `sudo`, `getent`, `id` and `date` are taken from `PATH`
  (absolute entries only); `openstack` and `sudo` (and `python3` with
  `--dedicated-user`) must not be in a file or directory that group or other
  can write.

What it does and prints:

- The credential name is fixed: `ostack-agent-reader`, reserved for this
  script, with the `reader` role and the description
  `ostack-agent read-only`. If a credential with that name already exists,
  it stops (exit 1) and tells you to remove it first with `--revoke`; it
  never replaces a credential silently.
- `--unrestricted` is never used. With `--access-rules FILE` the file must
  be an absolute path to a regular file (no symlink, at most 64 KiB) holding
  a JSON or YAML list of 1 to 100 rules, each exactly `service`, `method`
  `GET` and `path`; anything else is refused (exit 2) before any `openstack`
  call. The rules only take effect under the conditions of path (a).
- The secret is never shown: the output of the create call goes straight
  into a fixed writer that runs as `ostack-agent` (via `sudo -n runuser -u
  ostack-agent`) and stores it only in
  `~ostack-agent/.config/openstack/clouds.yaml` with mode `600` (atomic
  replace; a symlinked or foreign-owned file is refused). Only the
  `overcloud-reader` entry is replaced; other entries in that file are kept,
  but YAML comments and formatting in it are lost.
- On success it prints exactly three lines: `credential:` (the name),
  `expires:` (UTC) and `clouds.yaml:` (the file path); with `--role admin`
  a fourth line `role: admin` follows.
- If the credential was created but writing `clouds.yaml` failed, it deletes
  that credential again. If the create call itself failed, nothing is
  deleted (its state is unknown); it prints a hint to check
  `openstack application credential list` and to run `--revoke`.
- `--revoke` deletes `ostack-agent-reader` when it is listed and removes the
  `overcloud-reader` entry from the agent's `clouds.yaml`; both steps are
  tried even when one fails. It always prints the two lines `credential:`
  and `clouds.yaml:`, also when a step failed: check the exit code. Running
  it again is a no-op.
- Exit codes: `0` ok, `1` failed (missing prerequisite, credential already
  exists, create, write, delete or remove failed, interrupted), `2` usage
  error (including an invalid `--access-rules` file, or `--role admin`
  without `--accept-admin-risk` or `--dedicated-user`), wrong user (root or
  `ostack-agent`), `OS_AUTH_URL` missing, an invalid `OS_REGION_NAME` or
  `OS_INTERFACE`, or an empty or relative `PATH` entry.

The script does not make the credential read-only on the server side: the
`reader` role and the access rules protect exactly as much as described
above for paths (a) and (b).

**`--dedicated-user PROJECT`.** The credential then belongs to a Keystone
user `ostack-agent` instead of the operator. `PROJECT` is a project name or
ID (`[A-Za-z0-9_.-]`, at most 64 characters); a missing or ambiguous project
stops with exit 1. It needs `python3` with openstacksdk (the system package
on the director) and runs as admin from the operator's own `OS_*` auth
variables (`OS_AUTH_URL`, `OS_USERNAME`, `OS_PASSWORD`, `OS_PROJECT_NAME`,
...). `OS_CLOUD` (set by the standard `overcloudrc`) is ignored and
`clouds.yaml` is never read, so no `env -u OS_CLOUD` is needed. If this step
fails, it prints one `identity: ...` line and the hint, nothing else:

- The user `ostack-agent` is created in the project's domain if missing,
  with only the `reader` role on that one project. An existing user is
  reused only if it is enabled, has no role assignment other than `reader`
  on `PROJECT` (no other role, other project, domain, system or inherited
  scope) and is not a member of any group; otherwise it stops with exit 1
  and changes nothing on that user. If the user already has a credential
  `ostack-agent-reader`, it stops (exit 1) with one error line and nothing
  created or changed: remove it first with
  `--revoke --dedicated-user PROJECT`.
- The user's password is reset to a new random value on every run. It is
  never printed or stored, so nobody knows it; only the application
  credential is used afterwards.
- The Keystone user and its role assignment are never deleted, not even by
  `--revoke`. To remove them, as the operator (manual reference):

  ```sh
  openstack role remove --user ostack-agent --user-domain <domain> --project <project> reader
  openstack user delete --domain <domain> ostack-agent
  ```

  If a later step of a run fails, a newly created user can stay behind in
  the same way.
- Plain `--revoke` and `--revoke --dedicated-user PROJECT` revoke different
  credentials: plain `--revoke` deletes the operator's `ostack-agent-reader`,
  the dedicated form deletes only the one of user `ostack-agent` (and does
  not call the operator's `openstack` CLI). Run the revoke that matches the
  create mode. Both remove the `overcloud-reader` entry from `clouds.yaml`.
- Known limits: Keystone `[security_compliance]` settings such as
  `change_password_upon_first_use`, account lockout or PCI password history
  rules can make this mode fail, because it sets a new password and logs in
  with it on every run. Its behaviour under the RHOSP 17.1 (Wallaby)
  policies is not yet verified in a lab.

Security notes:

- If sudo I/O logging (`Defaults log_input`) applies to the `stack` to
  `ostack-agent` rule, sudo records the writer's input, which contains the
  secret, under `/var/log/sudo-io`. Make sure `log_input` is not active for
  this rule.
- A signal (Ctrl-C, `TERM`, `HUP`) during create can leave a credential or a
  half-done state behind: nothing is deleted then. Check
  `openstack application credential list` and run the script with
  `--revoke` (or `--revoke --dedicated-user PROJECT`).
- `OS_CACERT` is not written to the cloud entry. If the API needs a custom
  CA, add `cacert:` with the CA file path to the `overcloud-reader` entry
  yourself as `ostack-agent` (a later run of the script replaces the whole
  entry, so add it again then).
- The agent never runs this script: the script refuses the `ostack-agent`
  user, and the runtime profile (`runtime/claude-settings.json`) denies
  `openstack` and `sudo`.

**`--role admin --accept-admin-risk --dedicated-user PROJECT` (admin
credential).** With the default policies of RHOSP 17.1 some reads
(`ostack info hypervisor`, `service`, `agent`, and the server, volume and
port lists of every project with the all-projects option, see
`ostack info server`) need `admin` (see the policy note below). Without that option the lists
stay on the credential's own project (ports are filtered explicitly). This mode gives the dedicated Keystone user `ostack-agent` the
`admin` role on `PROJECT` and creates the credential with that role. Know
what that means before you use it:

- Keystone does not limit this credential: it can do everything an admin
  can, on the whole cloud (with the Wallaby default policies a project admin
  is effectively a cloud admin). Read-only is not enforced by the server but
  only inside the `ostack` process, which lets nothing but `GET`/`HEAD` and
  the token request leave it (HTTP guard), runs only the allowlisted
  list/show pairs of its `os` subcommand and does not start the `openstack_cli` child process
  for an admin credential (see the guard section after Configuration
  below).
- Nothing outside that process is guarded. While the credential is valid, a
  shell as `ostack-agent`, `claude` started outside the runtime profile, or
  any program that reads `~ostack-agent/.config/openstack/clouds.yaml` is a
  cloud admin. Keep operators from getting a shell as `ostack-agent`; see
  [Operator access without a shell as `ostack-agent`](#operator-access-without-a-shell-as-ostack-agent)
  for example sudoers rules and their limits.
- Consent is the flag `--accept-admin-risk`; there is no prompt. Right
  before the create call the script prints a fixed `WARNING:` (three lines)
  to stderr.
- The expiry is shorter and always set: `--expires-in-days` is 1 to 7, the
  default is 1 day (reader: 1 to 30, default 2). Rotate by `--revoke
  --dedicated-user PROJECT` and a new run.
- Only `--dedicated-user` is accepted: the credential never belongs to the
  operator's own admin user. An existing user `ostack-agent` is reused only
  if its role assignments are direct `reader` and/or `admin` on `PROJECT`
  (no other role, project, domain, system or inherited scope, no group);
  otherwise it stops with exit 1. A reader user from an earlier run is
  promoted (`admin` is added, `reader` stays). The other way round, the
  reader mode refuses a user that holds `admin`: remove the role first.
- `--unrestricted` is never used, and `--access-rules FILE` works as above
  (it only helps under the conditions of path (a)). The credential and cloud
  names stay `ostack-agent-reader` and `overcloud-reader`, so `config.yaml`
  and `--revoke` do not change. Its description,
  `ostack-agent admin (read-only enforced by ostack-agent)`, is no server-side
  limit either.
- `--revoke --dedicated-user PROJECT` deletes the credential but never the
  `admin` role of the user. Remove it by hand when you no longer need it
  (manual reference, as the operator):

  ```sh
  openstack role remove --user ostack-agent --user-domain <domain> --project <project> admin
  ```

#### Manual steps (reference)

Run either command as the operator, with the operator's own credentials, in
the project the agent should see. Do not pass `--unrestricted`. The command
prints the credential ID and secret once; hand them to the agent host
through a secure channel and store them only in `clouds.yaml` with
`chmod 600` (step 3). Use a short expiry: 1–2 days for a lab test (as in
the examples), and a short rotation period for production (days to a few
weeks, never open-ended). Rotate by creating a new credential and deleting
the old one, and revoke the credential as soon as a test is over:

```sh
openstack application credential delete ostack-agent-reader
```

Creating, rotating and deleting the credential is always a human step; the
agent never creates or deletes credentials.

Troubleshooting: if every API call with a credential that has access rules
returns `401`, `[keystone_authtoken] service_type` is unset on that service
(the default on RHOSP 17.1), or Keystone `[access_rules_config]` rejected
the rules. Use path (b) or ask the cloud owner for option (a).

Policy note for RHOSP 17.1 (Wallaby): with the default policies,
`os-hypervisors`, `os-services` and network `agents` usually require the
`admin` role (the new `reader` defaults for them are system-scoped, and an
application credential is always project-scoped). With the `reader` role
alone, `ostack info hypervisor` and `ostack info service` can therefore fail
with `403 Forbidden`, and `ostack info agent` can fail or show an empty
list; all other commands keep working, and `ostack cp-health` and the node
checks (`ostack node <node> uptime`, ...) still cover the control plane over
ssh. Network quota details may be refused the same way (`ostack info quota`
then shows an error row for `network` only). Options:

- Keep `reader` only (default): accept the 403 for those three commands.
- Preferred when those commands are needed: have the cloud owner grant
  `reader` the needed GET policies through a policy override in the
  director templates. This is a cloud configuration change, outside the
  agent.
- Not recommended: create the credential from a user that holds `admin` in
  the project. If you accept that risk anyway, use the script mode
  `--role admin --accept-admin-risk --dedicated-user PROJECT` described
  above instead of a manual credential, so that `ostack` enforces read-only
  in its own process. With the Wallaby default policies a project admin is
  effectively a cloud admin, and only access rules (path (a), which needs
  `service_type` set on every service) would stand between the credential
  and any write. If used at all, first prove in a lab that a non-GET
  request with this credential returns `401`/`403` on nova, neutron and
  cinder, and that a Keystone write (`POST /v3/users`) is refused.

The choice and its reasons are recorded in `docs/DECISIONS.md`.

### 3. clouds.yaml

With the script of step 2 this step is already done: it writes the
`overcloud-reader` entry in the shape of the example below (`auth_url` from
`OS_AUTH_URL`, `region_name` from `OS_REGION_NAME` when set, `interface`
from `OS_INTERFACE`, default `public`), as `ostack-agent` with mode `600`;
`OS_CACERT` is not written (see the security notes in step 2). Go on with
step 4.

Manual steps (reference), only when you created the credential with the
manual commands of step 2: put the credential in
`~/.config/openstack/clouds.yaml` in the home of
`ostack-agent` (`/home/ostack-agent/.config/openstack/clouds.yaml`). The file
must be owned by `ostack-agent` and readable by its owner only
(`chmod 600`). Always write it as `ostack-agent`, for example with
`sudo runuser -u ostack-agent -- tee /home/ostack-agent/.config/openstack/clouds.yaml`.
Do not create it as root and then `chown` it: a root `chown` on a path inside
a home the agent user controls follows symlinks. `setup-runtime-user.sh`
never changes ownership; a rerun only checks the owner and sets mode `600`:

```yaml
clouds:
  overcloud-reader:
    auth_type: v3applicationcredential
    auth:
      auth_url: https://overcloud.example.com:13000
      application_credential_id: <APP_CRED_ID>
      application_credential_secret: <APP_CRED_SECRET>
    region_name: regionOne
    interface: public
    identity_api_version: 3
```

```sh
chmod 600 ~/.config/openstack/clouds.yaml
```

Never put the secret in `config.yaml`, in the repository or in a shell
history line.

### 4. config.yaml

Copy [`config.example.yaml`](config.example.yaml) to `./config.yaml` or
`~/.config/ostack-agent/config.yaml` and set `platform: rhosp`, `cloud` (the
name in `clouds.yaml`, here `overcloud-reader`), `ssh_user: ostack-ro` and
the node inventory (see [Configuration](#configuration)). List **all**
controllers in `nodes` with `roles: [controller]` (usually three):
nova-scheduler, nova-conductor and placement-api can handle a request on any
controller, so an empty log search on one controller is not evidence. With a
controller missing from the inventory, "no matching log lines" means unknown,
not ruled out.

On RHOSP 17.1 the file can be generated from the TripleO Ansible inventory
instead, with `runtime/write-agent-config.sh` (run as the `stack` user on
the director, never as root or `ostack-agent`):

```bash
runtime/write-agent-config.sh
# or, with an explicit inventory and options:
runtime/write-agent-config.sh --inventory ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml \
  --cloud overcloud-reader --log-timezone +07:00 --force
```

The script runs `ansible-inventory -i <inventory> --list` once, as the operator,
and keeps its JSON (it holds passwords) in a shell variable only: it is
never written to a file and never printed. Still as the operator, it strips
that JSON with the system `python3` (`python3 -I -S
runtime/minimize-inventory.py`, next to the script; `python3` must come from
a `PATH` directory that group/other cannot write, and the filter file and
its directory must not be writable by group/other either) to the group
names with their `hosts`/`children` lists and the `ctlplane_ip` host
variable. Only this minimal JSON (group and host names plus `ctlplane_ip`)
ever reaches `ostack-agent`: group and host variables such as
`overcloud_admin_password` or `transport_url` are dropped before the user
boundary, because the agent user can change its own `venv` python. A
listing that is not a JSON inventory object stops here (exit 1), before the
agent user gets anything.

Without `--log-timezone`, the script then reads the time zone of the node
logs from the nodes themselves (TripleO containers mount the host
`/etc/localtime`, so the host zone is the log zone). `python3 -I -S
runtime/node-timezones.py hosts` (next to the script, same trust checks as
the inventory filter) prints the `Controller` and `Compute*` hosts that go
into `config.yaml`; every name must be a valid node name and not a group
name, and no other host is ever contacted. Then, as you (never as root or
`ostack-agent`), it runs exactly one ad-hoc Ansible command over the
inventory's own connection (the `tripleo-admin` channel), only to `stat
/etc/localtime`:

```bash
ansible -i <inventory> --one-line -m ansible.builtin.stat \
  -a 'path=/etc/localtime get_checksum=false get_mime=false get_attributes=false' <hosts>
```

`ansible` comes from your `PATH` with the same trust checks as the other
commands; there is no `--become` option and no other module (`command`,
`shell` and `raw` are never used). It runs under `timeout` (300 s), with
stdin from `/dev/null`, stderr discarded and at most 4 MiB of output.
`runtime/node-timezones.py zone` maps the `/etc/localtime` symlink of every
node (`../usr/share/zoneinfo/Asia/Jakarta` gives `Asia/Jakarta`; `UTC`,
`Etc/UTC`, `Etc/Universal`, `Etc/Zulu`, `Universal` and `Zulu` give `UTC`;
`posix/` and `right/` zones are refused) and the script prints one line,
e.g. `log_timezone: Asia/Jakarta (from /etc/localtime on 6 nodes)`, and
passes that zone to both the preview and the write. It stops with exit 1 and
writes nothing, never falling back to `UTC`, when a node is unreachable or
fails, is missing from the output, has an `/etc/localtime` that is not a
symlink or points to an unknown zone, when the nodes have different zones,
or when `ansible` fails, times out or prints more than 4 MiB; the message
never shows a host name and asks for `--log-timezone`. Use `--log-timezone
TZ` when the nodes cannot be reached from the director with Ansible, when
their zones differ (per-node zones are not written by this script; edit
`config.yaml` by hand), or to skip this step: with `--log-timezone` Ansible
is not run at all.

The script first pipes the minimal JSON to `config_writer check`, run as
`ostack-agent` like the preview below: it renders the same bytes and
compares them with the existing `config.yaml` (read only, nothing created).
When the file already holds exactly those bytes (a rerun, e.g. of
`install.sh`) the script prints `~ostack-agent/.config/ostack-agent/config.yaml
unchanged; nothing to write` and exits 0 without a preview or a prompt (no
terminal needed), so `install.sh` goes on to the ssh trust and the doctor.
When the file exists with other content and `--force` is not given, it stops
with exit 1 before the preview and asks for `--force`. A missing file, or
other content with `--force`, goes on as below; any other answer of the
check fails closed (exit 1).

The script then pipes the minimal JSON to the config
writer run as `ostack-agent` (`sudo -n /usr/sbin/runuser -u ostack-agent`,
so the TripleO root sudo rule of `stack` is enough), shows the preview with
its warnings, and asks for confirmation:
`Write this to ~ostack-agent/.config/ostack-agent/config.yaml? [y/N]`. Only
`y` or `yes` writes; any other answer, end of input or a stdin that is not
a terminal writes nothing (exit 1). There is no option to skip the
confirmation. The write gets exactly the same bytes as the preview.
Options:

- `--inventory PATH`: absolute path of a readable inventory file owned by
  you (a symlink is followed). Without it the script uses the only
  `~/overcloud-deploy/*/tripleo-ansible-inventory.yaml` of your passwd
  home and prints its path; with none or more than one it stops and asks
  for `--inventory`.
- `--cloud NAME`: cloud name in `clouds.yaml` (default `overcloud-reader`,
  the name `create-reader-credential.sh` writes).
- `--log-timezone TZ`: time zone of the node logs (`UTC`, an offset such
  as `+07:00` or an IANA zone such as `Asia/Jakarta`). Without it the zone
  is read from `/etc/localtime` of the nodes as described above.
- `--force`: replace an existing `config.yaml` with other content; the old
  file is first kept as a backup (see below). Without it an existing file
  with other content is never replaced. An identical file is reported
  unchanged with or without `--force`.
- `--help`: usage.

Exit 0 = written or unchanged, 1 = failed or not confirmed (the exit code 1 or 2 of a
failing config writer is passed on), 2 = usage error (one fixed line,
argument values are never echoed) or wrong user.

The script only wraps the filter and the config writer; for reference, the
same by hand, from the repository directory. Pipe it, do not save the
listing to a file, and never pipe the full listing to `runuser`: the
inventory holds passwords, so always put the filter in between, run as you
(not as `ostack-agent`):

```bash
# as stack on the director: preview (prints config.yaml, writes nothing)
ansible-inventory -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml --list \
  | /usr/bin/python3 -I -S runtime/minimize-inventory.py \
  | sudo runuser -u ostack-agent -- ~ostack-agent/venv/bin/python -I -m ostack_agent.config_writer \
      preview --cloud overcloud-reader
# write ~ostack-agent/.config/ostack-agent/config.yaml
# (the writer does not read the node zone: add --log-timezone +07:00 for
# non-UTC nodes; --force to replace a file; "check" instead of "write" only
# prints absent, unchanged or differs and writes nothing)
ansible-inventory -i ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml --list \
  | /usr/bin/python3 -I -S runtime/minimize-inventory.py \
  | sudo runuser -u ostack-agent -- ~ostack-agent/venv/bin/python -I -m ostack_agent.config_writer \
      write --cloud overcloud-reader
```

Hosts of the `Controller` group
become `roles: [controller]`, hosts of `Compute*` groups (`Compute`,
`ComputeInstanceHA`, ...) `roles: [compute]`; other roles are left out and a
custom `Controller*` group gives a warning on stderr. The address is the
`ctlplane_ip` host variable only (unspecified, loopback, multicast and
link-local addresses are refused); no other host variable is read, so
passwords in the inventory never reach the file. `write` stores exactly the
`preview` output in `~/.config/ostack-agent/config.yaml` of the agent user
(home from the passwd database, never `$HOME` or `$OSTACK_CONFIG`; directory
0700, file 0600, atomic replace). An existing file with exactly these bytes
is left alone (`config writer: unchanged ~/.config/ostack-agent/config.yaml`,
exit 0, no backup, not rewritten). It never replaces an existing file with
other content without `--force`; with `--force` the old file is first copied to
`config.yaml.bak.<UTC timestamp>` in the same directory, and nothing is
changed when that copy fails. A symlinked or foreign-owned `config.yaml` is
always refused. Input is capped at 8 MiB. Exit 0 = done, 1 = error (one fixed
line, values are never echoed), 2 = usage error.

### 5. ssh access to the nodes

On each overcloud node, install the read-only wrapper and the `ostack-ro`
user as described in [node-wrapper/INSTALL.md](node-wrapper/INSTALL.md);
on RHOSP 17.1 the operator (never the agent) can do that with the playbook in
[Install with Ansible (recommended)](node-wrapper/INSTALL.md#install-with-ansible-recommended).
When the agent host is the director, the playbook reads the public key from
`/var/lib/ostack-agent/ostack-ro.pub` (written in step 1) by default;
`-e ostack_agent_pubkey_file=<path>` is only needed for a key elsewhere.
On the agent host, `ostack-agent` uses a dedicated key that is used for
nothing else: `setup-runtime-user.sh` already created
`~/.ssh/id_ed25519_ostack_ro` and printed its public key (step 1). Only if
the script was not used, create the same key as `ostack-agent`:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_ostack_ro -C ostack-agent-ro
```

Install its public key on the nodes (INSTALL.md step 3). Then add the host
keys of the nodes and the ssh settings for them to `ostack-agent`.

#### Trust the node host keys with the script (primary way)

After step 4, run `runtime/write-agent-ssh-trust.sh` as the `stack` user on
the director (not as root and not as `ostack-agent`):

```bash
runtime/write-agent-ssh-trust.sh
# or, with an explicit inventory:
runtime/write-agent-ssh-trust.sh --inventory ~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml
```

It picks the inventory like `write-agent-config.sh` (`--inventory PATH`,
absolute, or the only `~/overcloud-deploy/*/tripleo-ansible-inventory.yaml`),
lists it once with `ansible-inventory --list` (kept in memory only, never
written to a file) and strips it as you with `runtime/minimize-inventory.py`
and `runtime/node-host-keys.py targets` to the `Controller` and `Compute*`
nodes and their `ctlplane_ip`. The host keys are read from the nodes
themselves, as you, over the `tripleo-admin` channel the inventory already
trusts, with exactly one ad-hoc Ansible call that may only read one public
file (no become option, no other module, under a 300 s timeout):

```bash
ansible -i <inventory> --one-line -m ansible.builtin.slurp \
  -a 'src=/etc/ssh/ssh_host_ed25519_key.pub' <Controller and Compute hosts>
```

The keys are never scanned from the network (no trust on first use).
`runtime/node-host-keys.py keys` turns that output into one
`<ctlplane_ip> ssh-ed25519 <key>` line per node; a node unreachable or
failed, missing, or without exactly one valid ed25519 key stops the script
(exit 1) before anything reaches `ostack-agent`. The lines are first piped
to `python -I -m ostack_agent.ssh_writer check` run as `ostack-agent` (read
only, nothing created): it builds the same plan as `preview`/`write` and
prints one word. `unchanged` (both `known_hosts` and `config` already hold
exactly the bytes `write` would store, e.g. on a rerun of `install.sh`)
makes the script print `ssh trust: ~ostack-agent/.ssh/known_hosts and
~ostack-agent/.ssh/config already up to date; nothing written` and exit 0
without a preview or a prompt (stdin is not read, no terminal needed), so
`install.sh` goes on to the doctor. A conflict stops here (exit 1, the
conflict lines on stderr, nothing written); `differs` goes on, and any
other answer of the check fails closed (exit 1). The lines are then piped to
`python -I -m ostack_agent.ssh_writer preview` run as `ostack-agent`
(`sudo -n /usr/sbin/runuser`), which shows the keys to add and the managed
`~/.ssh/config` block (`User ostack-ro`, `IdentityFile
~/.ssh/id_ed25519_ostack_ro`, `IdentitiesOnly`, `StrictHostKeyChecking`,
`BatchMode`, `UpdateHostKeys no`). A conflict (another key or another `Host`/`Match` entry for a
node address) stops the script without a prompt: check it by hand, the
writer never replaces a key. Otherwise the script asks for confirmation on
the terminal (only `y`/`yes` continues; there is no option to skip it) and
pipes the same lines to `... ssh_writer write`, which updates
`~ostack-agent/.ssh/known_hosts` and `~ostack-agent/.ssh/config` (mode 600,
atomic, a changed file is backed up first). Running it again is safe: keys
already present and an unchanged block are left as they are. Exit 0 =
written or already up to date, 1 = failed, conflict or not confirmed, 2 = usage error (argument
values are never echoed) or wrong user.

Upgrade note: a block written by an older version has no `UpdateHostKeys no`
line, so the first rerun of `write-agent-ssh-trust.sh` (or of `install.sh`)
after the upgrade shows the preview `~/.ssh/config: managed block replaced`
and asks for confirmation once; later reruns are `already up to date`.
`UpdateHostKeys no` (in the block and as `-o UpdateHostKeys=no` on every ssh
call of the adapter, `doctor` and the installer check) stops OpenSSH from
adding the nodes' rsa/ecdsa host keys to `known_hosts` after a connection and
from writing `known_hosts.old`, so `known_hosts` stays exactly the verified
ed25519 keys. Extra rsa/ecdsa lines or a `known_hosts.old` written by an
older version are not removed automatically: after checking them, delete
them by hand.

#### Manual steps (reference)

Tell ssh to use the key for the node addresses in `~/.ssh/config` of
`ostack-agent`:

```text
Host 192.0.2.*
    IdentityFile ~/.ssh/id_ed25519_ostack_ro
    IdentitiesOnly yes
    UpdateHostKeys no
```

`UpdateHostKeys no` keeps ssh from adding the nodes' other host keys
(rsa/ecdsa) to `known_hosts` and from writing `known_hosts.old` after a
connection, so the file keeps only the ed25519 keys you verified.

The adapter calls ssh with `BatchMode=yes` and `StrictHostKeyChecking=yes`
and `ssh_user: ostack-ro`, so there is never a prompt: the host keys of all
nodes must already be in `~/.ssh/known_hosts` of `ostack-agent`. Scan each node's key into a
temporary file first and print its fingerprint:

```sh
keyfile=$(mktemp)
ssh-keyscan -t ed25519 192.0.2.10 > "$keyfile"
ssh-keygen -lf "$keyfile"
```

Compare it with the fingerprint shown on the node itself (console or an
already trusted session):

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Only when both match, append the key and remove the temporary file:

```sh
cat "$keyfile" >> ~/.ssh/known_hosts
rm -f "$keyfile"
```

### 6. Verify

Run every check in this step **as `ostack-agent`**: an admin opens a shell
with `sudo runuser -l ostack-agent`, then runs `. ~/venv/bin/activate` and
`cd ~/ostack-agent`. These must work; run them in order, each one checks
one more layer:

```sh
ostack detect
ostack info server
ostack logs <service> --since 1h
ostack node <node> uptime
ostack cp-health
```

1. `ostack detect` prints `rhosp` (config and platform).
2. `ostack info server` lists servers (clouds.yaml, credential, access
   rules, if used).
3. `ostack logs <service> --since 1h` prints log lines (or reports that
   none matched) from the nodes of that service (ssh key, known_hosts,
   wrapper log access).
4. `ostack node <node> uptime` answers from one node (ssh key, known_hosts,
   wrapper).
5. `ostack cp-health` shows the pacemaker and container summary of the
   controllers (wrapper sudoers rules).

Then check the isolation of the user. Still as `ostack-agent`, both of these
must fail:

```sh
cat /home/stack/overcloudrc
ssh tripleo-admin@<node>
```

- `cat /home/stack/overcloudrc` must fail with `Permission denied`: the
  agent user cannot read the director credentials.
- `ssh tripleo-admin@<node>` must fail (`Permission denied`, no shell): the
  agent key only works for `ostack-ro` and its wrapper. If it asks for a
  password, press Ctrl-C; that counts as failed too.

`ostack-agent doctor` (see [below](#ostack-agent-doctor)) repeats the
`overcloudrc` check without reading the file and also checks
`config.yaml`, the agent's `clouds.yaml` (private, with the `cloud` entry), that the reader credential authenticates (`ostack info quota`) and how long it stays valid (`ostack info credential --json`), the runtime profile, that every node answers the wrapper
`version` over ssh, the optional extras and the `C.UTF-8` locale; it must show no `FAIL` line.

Finally an admin (not `ostack-agent`) runs:

```sh
sudo -l -U ostack-agent
```

It must show that `ostack-agent` is not allowed to run sudo (no sudo
rules). This manual check matters because `setup-runtime-user.sh` only
looks for sudoers entries in `/etc/sudoers` and `/etc/sudoers.d/`; it does
not see rules from another `@includedir`/`#includedir` path or from
SSSD/LDAP, while `sudo -l -U` does.

### 7. Run the agent

Start the agent with `ostack-agent` as the user `ostack-agent`, with the
virtualenv `~/venv` active so `ostack` is on `PATH`:

```sh
sudo runuser -l ostack-agent
source ~/venv/bin/activate
ostack-agent
```

`ostack-agent` without arguments is the same as `ostack-agent chat` and as
`ostack chat` (same preflight checks, same `claude` command); `ostack chat`
keeps working but is deprecated (one note on stderr). With `agent: provider: openai-compat` in `config.yaml`,
`ostack-agent` and `ostack-agent chat` run the in-process agent instead (see
[`ostack-agent chat` with `openai-compat`](#ostack-agent-chat-with-openai-compat)).
How to choose a provider, what data leaves the host and the security model
of each provider are in
[Agent application (ostack-agent)](#agent-application-ostack-agent).

`ostack-agent` runs the preflight checks first and refuses to start (one line
on stderr, exit code 1) when one fails: it refuses root and the TripleO
`stack` user, checks that `runtime/claude-settings.json` in the deploy root
is byte-identical to this version (profile hash, no symlink), and that there
is no `.claude/settings.local.json` (and no `.claude/settings.json` other
than an exact copy of the profile). It then starts Claude Code as
`ostack-agent` from the deploy copy `~/ostack-agent` (`deploy_root` in
`config.yaml`) with `runtime/claude-settings.json` from that deploy root, so
the skills in `.claude/skills/` are loaded. Then ask in plain language, for
example "is the control plane healthy?" or "why is server `<id>` in ERROR?".
See [Skills](#skills) and
[`ostack chat` and `ostack ask`](#ostack-chat-and-ostack-ask). For one
question without an interactive session (the same as
`ostack-agent ask "..."` unless `config.yaml` has an `agent:` section, see
[`ostack-agent ask` with `openai-compat`](#ostack-agent-ask-with-openai-compat)
and [`ostack-agent ask` with `claude-code`](#ostack-agent-ask-with-claude-code)):

```sh
ostack ask "is the control plane healthy?"
```

`ostack chat` and `ostack ask` print a warning on stderr (and still start)
when `~/.claude/settings.json` of `ostack-agent` could widen the permissions
or cannot be checked. The check is an allowlist: the file is harmless only
when it is a UTF-8 JSON object of at most 64 KiB (a regular file, not a
symlink, no repeated keys) whose top-level keys are only `$schema`, `theme`,
`permissions`, `autoUpdatesChannel` (only `"stable"` or `"latest"`) and
`spinnerTipsEnabled` (only `true` or `false`), and whose `permissions`
holds only `deny`, `ask`, an
empty `allow` or `additionalDirectories` list, `defaultMode: "default"` or
`disableBypassPermissionsMode: "disable"`; any other key (for example
`hooks`, `env`, `statusLine`, `enabledPlugins`, `model`, `outputStyle`)
or any other value of those two keys gives the warning.
Files written by the Claude CLI itself, such as `{"theme":"auto"}` at login
or `{"autoUpdatesChannel":"stable"}` at install, give no warning
(`autoUpdatesChannel` has no effect on the session: the launcher always
sets `DISABLE_AUTOUPDATER=1`). The warning names only the
path, never the file content. They never pass
`OS_PASSWORD`, `OS_TOKEN`, `OS_AUTH_TOKEN`,
`OS_APPLICATION_CREDENTIAL_SECRET` or `OS_CLIENT_SECRET` to Claude Code
(the warning names the variable, never its value); `ostack` reads the
credential from `clouds.yaml` (`OS_CLOUD`). Installing the Claude Code CLI
for this user is not covered here. The deploy root and its `runtime/`
directory belong to `ostack-agent` and must not be writable by group or
other.

The main boundary is the OS user `ostack-agent` (step 1): it cannot read
the director credentials, has no sudo rules and its ssh key only reaches the
node wrapper. The runtime permission profile below is the second layer on
top of that boundary, not a replacement for it.

The operator session always runs with the runtime permission profile
`runtime/claude-settings.json`. It allows `ostack` commands without a
prompt and the `Read`, `Grep` and `Glob` tools inside the
directory the session starts from (`Read(./**)` and `Grep(./**)`, that is
the deploy copy; Claude Code ignores a separate `Glob` rule, `Read(./**)`
covers `Glob`). It denies `openstack`, `oc`, `ssh`, `scp`, `curl`, `wget`,
`podman` and `sudo`, the `Edit`, `Write` and `NotebookEdit` tools,
`WebFetch` and `WebSearch`. A session cannot start a nested agent session,
in two layers: the profile denies `ostack chat`, `ostack ask` and
`ostack-agent` (deny wins over the `ostack` allow), and every launched
session carries the environment marker `OSTACK_AGENT_SESSION=1`; `ostack
chat`, `ostack ask` and `ostack-agent` (with or without `chat`/`ask`, every
provider) exit 1 with `refusing to start an agent session inside an agent
session` before reading `config.yaml` when `OSTACK_AGENT_SESSION` or
`CLAUDECODE` (set by Claude Code in its tool shell) is present. This also
refuses starting the agent from inside any other Claude Code session; the
read-only tool commands (`ostack detect`, `info`, `events`, `logs`,
`cp-health`, `node`) are not affected. It also denies reading these secret paths (the
credential secret, ssh keys and director credentials must never reach the
LLM; `ostack` reads what it needs itself): `~/.config/openstack/**`,
`~/.ssh/**`, `/etc/openstack/**`, `~/overcloudrc`, `~/stackrc`, any
`~/*rc`, `~/overcloud-deploy/**`, `~/tripleo-deploy/**`,
`~/undercloud-passwords.conf`, and `clouds.yaml` or `secure.yaml` anywhere
below the start directory (`**/clouds.yaml` is
relative to the start directory, not the whole file system). It also sets
`disableBypassPermissionsMode` to `disable`. On RHOSP
17.1 with the default policies the `reader` role does not block writes on the
server side (step 2), so the client-side guard `ostack_agent.readonly`, this
profile and the node wrapper are the real read-only layers (see the cloud
owner section below).

For background, this is what `ostack-agent` (and `ostack chat`) runs from
the deploy root (with
the absolute path of the profile); do not start `claude` by hand:

```sh
claude --settings runtime/claude-settings.json
```

Passing the profile with `--settings` is the primary way. Claude Code
ignores the allow rules of a project `.claude/settings.json` until the
workspace is trusted; the deny rules still apply. With only a copied
`.claude/settings.json`, every `ostack` call therefore asks for approval
until the workspace trust dialog is accepted. `--settings` does not depend on
workspace trust.

Alternatively, copy the profile to `.claude/settings.json` only in the
operator's deploy copy of the repository (the directory the operator session
runs from), never in a development checkout: the development agents need
`Edit`, `Write` and `pytest`. `ostack chat` accepts that
`.claude/settings.json` only as a regular file byte-identical to the profile
and refuses to start otherwise.

The profile is not an "`ostack` only" allowlist. Claude Code also approves
its own built-in read-only commands without a prompt, such as `id`, `ls` and
`cat` on files inside the working directory, also as part of a compound
command such as `ostack info server` followed by `; id`. Commands that
write, use the network, redirect output outside the working directory or
touch the denied secret paths are still denied or ask for approval.
Therefore:

- The deploy copy must hold no secrets: no `clouds.yaml`, `secure.yaml`,
  rc files, ssh keys or passwords (`ostack` reads the credential from
  `~/.config/openstack/clouds.yaml`, outside the deploy copy).
- Always start the session from the deploy copy, never from `~` or another
  directory with secrets: the start directory bounds what built-in commands
  and `Read(./**)` can reach.

Claude Code merges permission rules from several files: the user settings
(`~/.claude/settings.json`), the project settings (`.claude/settings.json`),
the local project settings (`.claude/settings.local.json`) and the file given
with `--settings`. Any of the other files can allow again what this profile
does not allow, so on the agent host:

- Refuse every permission prompt for a command that is not `ostack` (also
  for `ostack-agent`), and every prompt to read a file outside the deploy copy.
  A prompt means the agent asked for something the profile does not allow.
- There must be no `.claude/settings.local.json` in the deploy copy:
  `ls .claude/settings.local.json` must fail. Do not accept "always allow"
  prompts in the operator session, since they write to that file.
- Keep no permissive allow rules at the user level (`~/.claude/settings.json`)
  of the account that runs the agent.
- Never run the operator agent with `--dangerously-skip-permissions` (the
  profile disables that mode).
- For a lab test, create the reader credential with a short `--expiration`
  (1–2 days) and revoke it afterwards with
  `runtime/create-reader-credential.sh --revoke` (step 2) or manually with
  `openstack application credential delete <name>`, run by the operator with
  the operator's own credentials (a human step; the agent never creates or
  deletes credentials).

### Operator access without a shell as `ostack-agent`

A shell as `ostack-agent` (also through `runuser -l`, `sudo -iu` or
`sudo -u ostack-agent -s`) can read
`~ostack-agent/.config/openstack/clouds.yaml`, so while an admin credential
(step 2, `--role admin`) is valid that shell is a cloud admin, and with a
reader credential it holds the reader secret. Operators who should only use
the agent can get sudo rules that run nothing but `ostack-agent` as that
user. The example
[`runtime/sudoers-ostack-agent-operators.example`](runtime/sudoers-ostack-agent-operators.example)
is only an example: no script installs it. It allows the group
`%ostack-operators` (a placeholder) to run, as `(ostack-agent)` only,
`/home/ostack-agent/venv/bin/ostack-agent` with exactly these arguments:
none, `chat`, `ask *`, `status`, `doctor`, `doctor --json`, `audit`,
`audit *` and `--version`. `login` and `logout` are not in it: storing or
removing the provider token stays an admin task (`sudo runuser -l
ostack-agent`). `ostack-agent` refuses any unknown command or option with
exit 2, so the wildcards of `ask *` and `audit *` only pass the question
and the documented options.

Install it as root on the agent host. Do not edit the tracked file in the
checkout: copy it out to a root-owned file first, replace
`ostack-operators` there with the name of a group of operators without
root, check the copy with `visudo`, then install it with fixed owner and
mode:

```sh
install -m 0600 -o root -g root runtime/sudoers-ostack-agent-operators.example /root/ostack-agent-operators.sudoers
vi /root/ostack-agent-operators.sudoers
visudo -cf /root/ostack-agent-operators.sudoers
install -m 0440 -o root -g root /root/ostack-agent-operators.sudoers /etc/sudoers.d/ostack-agent-operators
visudo -c
```

Then check what an operator really gets with `sudo -l -U <operator>`: it
must list only the rules of this file as `(ostack-agent)`, and no host-wide
`Defaults` that weaken them (see the limits below).

An operator in that group then starts the agent with the absolute venv
path (sudo asks for the operator's own password):

```sh
sudo -u ostack-agent /home/ostack-agent/venv/bin/ostack-agent
sudo -u ostack-agent /home/ostack-agent/venv/bin/ostack-agent chat
sudo -u ostack-agent /home/ostack-agent/venv/bin/ostack-agent ask "is the control plane healthy?"
sudo -u ostack-agent /home/ostack-agent/venv/bin/ostack-agent doctor
sudo -u ostack-agent /home/ostack-agent/venv/bin/ostack-agent audit --since 1h
```

Know the limits of this isolation:

- It only holds for operators without root. Anyone with sudo to root can
  still become `ostack-agent`, including `stack` on a TripleO director
  (its default rule is `(root) NOPASSWD: ALL`). The admin who installs and
  maintains the agent needs no rule from this file and keeps using `sudo
  runuser -l ostack-agent`.
- Never give these operators a shell, `runuser`, `su`, `sudoedit`, an
  editor, `python`, `ostack` or `claude` as `ostack-agent`, and keep the
  runas user exactly `(ostack-agent)` (never `ALL` or `root`). Each of those
  opens a shell or reads the credential.
- The environment is cleaned by the default `env_reset` of sudo, so
  `PYTHONPATH`, `LD_PRELOAD`, `CLAUDECODE` or `OSTACK_AGENT_SESSION` of the
  operator do not reach `ostack-agent`. The example deliberately has no
  `SETENV` tag (no environment passed on) and no `NOPASSWD` tag (the
  operator types a password). Do not add `env_keep` or `Defaults` changes
  for it. Host-wide `Defaults` in `/etc/sudoers` or another file in
  `/etc/sudoers.d/` (for example `!env_reset` or a broad `env_keep`) still
  apply to these rules and can weaken the isolation, so check every
  operator with `sudo -l -U <operator>` after the install.
- `/export` in the chat writes a new `.md` file as `ostack-agent` (mode
  `0600`, never overwritten) at the path the operator chooses, so it can
  only go where `ostack-agent` may write, and the operator reads the file
  back only as `ostack-agent` or root. That includes the deploy copy where
  Claude runs: an operator could create a new memory file there (such as
  the local variant of `CLAUDE.md`) or a file under `.claude/`, which the `claude-code` provider may load as
  instructions in later sessions of every operator. Read-only is still
  enforced (the runtime profile and the argv and HTTP guards), so the risk
  is misleading answers, not writes to the cloud; restricting the `/export`
  directory is a planned follow-up.
- The audit log (see
  [`ostack-agent audit`](#ostack-agent-audit-audit-log)) records the
  operator from the kernel login uid, which stays the real operator under
  sudo, together with `SUDO_USER`. The log is shared: every operator in
  the group can read all records with `ostack-agent audit`.

### Server-side read-only on RHOSP 17.1 (cloud owner)

On a default RHOSP 17.1 cloud the `reader` role is not blocked on the server
side for writes (step 2), so the read-only guarantee rests on these layers,
in this order:

1. The client-side guard `ostack_agent.readonly`: `ostack` only calls
   allowlisted read operations and refuses everything else (see
   [Read-only guard](#read-only-guard)).
2. The runtime permission profile `runtime/claude-settings.json`: it
   allows `ostack` without a prompt and denies `openstack`, `oc`, `curl`,
   `ssh` and the secret paths, so the LLM cannot call the APIs with the
   credential directly; built-in read-only commands of Claude Code still
   run inside the deploy copy, which must hold no secrets (step 7).
3. The node wrapper (`node-wrapper/`): the ssh key of `ostack-ro` can only
   run the wrapper's whitelisted read checks (step 5).

Underneath these layers, the main boundary on the agent host is the OS
user `ostack-agent` (step 1): the agent never runs as `stack`, cannot read
the director credentials and has no sudo rules. The runtime profile is the
second layer on top of that user, and it only applies to sessions started as
`ostack-agent` from the deploy copy `~/ostack-agent`.

The cloud owner (not the operator session, and never the agent) can add a
server-side layer. This is an open decision in `docs/DECISIONS.md`
("lapisan read-only sisi server"); the options are:

- **(a) Set `service_type` and use access rules (narrowest).** Set
  `[keystone_authtoken] service_type` for nova, neutron and cinder through
  TripleO hieradata (`ExtraConfig`), redeploy, then create the credential
  with the GET-only access rules (step 2, path (a)). Only the exact `GET`
  paths in `access-rules.example.yaml` are then accepted by those services.
  For example (verify the hieradata keys against the puppet modules of the
  installed release before use):

  ```yaml
  parameter_defaults:
    ExtraConfig:
      nova::keystone::authtoken::service_type: compute
      neutron::keystone::authtoken::service_type: network
      cinder::keystone::authtoken::service_type: volumev3
      glance::api::authtoken::service_type: image
  ```

- **(b) Policy override.** Override the write rules so that a token with
  only `reader` fails them, using a positive `role:member` check. Do not
  write rules such as `not role:reader`: Keystone's default implied roles
  (admin implies member, member implies reader) put `reader` in every
  member and admin token too, so such a rule would refuse every normal user.
  A partial example environment file in the TripleO `key`/`value` format:

  ```yaml
  parameter_defaults:
    NovaApiPolicies:
      ostack-ro-servers-create:
        key: "os_compute_api:servers:create"
        value: "role:admin or (role:member and project_id:%(project_id)s)"
      ostack-ro-servers-stop:
        key: "os_compute_api:servers:stop"
        value: "role:admin or (role:member and project_id:%(project_id)s)"
      ostack-ro-servers-delete:
        key: "os_compute_api:servers:delete"
        value: "role:admin or (role:member and project_id:%(project_id)s)"
    NeutronApiPolicies:
      ostack-ro-create-port:
        key: "create_port"
        value: "role:admin or (role:member and project_id:%(project_id)s)"
    CinderApiPolicies:
      ostack-ro-volume-create:
        key: "volume:create"
        value: "role:admin or (role:member and project_id:%(project_id)s)"
  ```

  Warnings for option (b):
  - It is a cloud configuration change made by the cloud owner, not by the
    agent, and it only takes effect after `openstack overcloud deploy` with
    the environment file.
  - Test it in a lab first, with the negative write tests from
    `docs/lab-tests/2026-11-29-rhosp17.1.md` (requests that change nothing
    even when the policy allows them); every one must return `403`.
  - The example is partial: every other write rule of nova, neutron and
    cinder stays open until it is overridden too. Verify the rule names
    against the installed service version, for example with
    `oslopolicy-policy-generator --namespace nova`.
  - It can break users or applications that hold only `reader` or a custom
    role and rely on the old `admin_or_owner` defaults.

- **(c) Accept the risk.** Keep the default policies and rely on the three
  agent-side layers above, with a credential that has a short expiry and is
  revoked with `openstack application credential delete` right after use
  (step 2).

In every option the credential lives only in `clouds.yaml` with `chmod 600`
on the agent host, and is never shown to the LLM (the runtime profile denies
reading it).

## RHOSO 18 (preview)

RHOSO support in the CLI is partial: `ostack cp-health` and `ostack logs`
(control plane pods only) work with `platform: rhoso`, and also with
`platform: auto` (or no config file) when [detection](#ostack-detect) finds
an `OpenStackControlPlane` with its one read-only
`oc get openstackcontrolplane` (any RHOSO version; the detector runs once per
command). Setting `platform: rhoso` in `config.yaml` is still recommended:
the probe is not verified in a lab yet, it uses the runtime user's active
kubeconfig, and it can wait up to 60 seconds when the cluster is not
reachable before the command goes on (or fails). Of the EDPM data plane
services only `nova-compute` logs can be read (over ssh, see
[`nova-compute` on EDPM nodes](#nova-compute-on-edpm-nodes));
`ostack node` works on EDPM data plane nodes only (see
[`ostack node` on RHOSO (EDPM)](#ostack-node-on-rhoso-edpm)). The runtime skills read
[`references/rhoso.md`](.claude/skills/openstack-rca/references/rhoso.md)
for RHOSO (log services, CR status, what cannot be read yet; not verified in
a lab).
The cluster-side read-only boundary comes first: a cluster admin applies
[`rhoso-rbac.example.yaml`](rhoso-rbac.example.yaml), one ServiceAccount
bound to a namespaced Role with `get`/`list` only on pods, pod logs, events
and the OpenStack control plane and data plane CRs (no secrets, no
`pods/exec`), and issues a short-lived token for the `ostack-agent` user.
See [`docs/rhoso-rbac.md`](docs/rhoso-rbac.md) for the steps, the token and
kubeconfig rules and the verification. Not verified in a lab yet.

### `ostack cp-health` on RHOSO

With `platform: rhoso` (or `auto` with a detected RHOSO), `ostack cp-health` reads the status of the
`OpenStackControlPlane` and `OpenStackDataPlaneNodeSet` custom resources (CRs)
with two fixed calls, `oc get <kind> --namespace=openstack -o json`, run by
the agent itself (argument list, no shell, checked by the read-only `oc`
guard; never `oc exec`/`oc rsh`, no ssh, no `nodes` needed in `config.yaml`).
`oc` uses the kubeconfig of the `ostack-agent` user. Only CR name,
`Ready` and other conditions that are not `True`, `observedGeneration`,
`deployedVersion` and (node sets) `deployed` are read; `spec`, annotations
and everything else never reach the output. `--node` is not supported
(exit 1).

```console
$ ostack cp-health
overall: DEGRADED
controlplane openstack | ready: no | version: 18.0.0-fictional.1 | deployed: -
condition: Ready=False Error: OpenStackControlPlane Nova error occurred NovaAPI deployment not ready
condition: OpenStackControlPlaneNovaReady=False Error: OpenStackControlPlane Nova error occurred NovaAPI deployment not ready
condition: OpenStackControlPlaneTelemetryReady=Unknown Init: OpenStackControlPlane Telemetry not started
nodeset edpm-compute-0 | ready: yes | version: 18.0.0-fictional.1 | deployed: yes
nodeset edpm-compute-1 | ready: no | version: - | deployed: no
condition: Ready=False Error: Deployment error occurred in edpm-deployment-1 for the configure-network service
condition: DeploymentReady=False Error: Deployment error occurred in edpm-deployment-1 for the configure-network service
condition: NodeSetDNSDataReady=False Requested: NodeSet DNSData not ready

$ ostack cp-health --json
{"overall": "DEGRADED", "platform": "rhoso", "controlplane": {"verdict": "DEGRADED", "parsed": true, "items": [{"name": "openstack", "ready": false, "stale": false, "deployed_version": "18.0.0-fictional.1", "deployed": null, "conditions_not_true": [{"type": "Ready", "status": "False", "reason": "Error", "message": "...", "severity": "Warning"}, ...], "conditions_omitted": 0}], "items_omitted": 0}, "nodesets": {...}, "errors": []}
```

One line per CR: `ready` is `yes`/`no`/`?` (no `Ready` condition), `deployed`
is `-` for the control plane, `| stale` is added when the operator has not
processed the latest spec change (`observedGeneration` < `generation`).
At most 3 `condition:` lines per CR (the last becomes `condition: ... N more`),
at most 32 CRs per kind (`nodeset: ... N more`), at most 40 lines in total
(CR lines give way first, `error:` lines are always kept). All text is
redacted.

Verdict (fail closed), from the per-kind verdict of each CR list:

- `DEGRADED` when any CR has `Ready=False` or a node set has `deployed: false`.
- `OK` only when both kinds were read and recognized, each has at least one
  CR (none hidden), every CR is `Ready=True` and not stale, and there is no
  `error:` line.
- `UNKNOWN` otherwise: a kind could not be read (`error: <kind>: oc failed
  (exit N): ...`, `oc timed out after 60s`, `oc client not found`), its output
  was not recognized (`error: <kind>: output not recognized`), an empty list
  (`controlplane: none found` / `nodeset: none found`), a stale CR, or a CR
  without a `Ready` condition.

Exit code 1: both kinds failed (stderr `ostack: all nodes failed` plus one
`error: <kind>: ...` line per kind, no `overall:` line), nothing usable was
read (`overall: UNKNOWN` with only `error:` lines), `--node` was given, or the
read-only guard refused an `oc` call (the argv is never echoed).

### `ostack node` on RHOSO (EDPM)

Not verified in a lab yet. With `platform: rhoso` (or `auto` with RHOSO
detected), `ostack node` runs the same whitelisted checks (`uptime`, `df`,
`free`) over ssh through the same [node wrapper](#node-wrapper), but only on
EDPM data plane nodes (RHEL 9 compute nodes). There is no `oc exec`,
`oc rsh` or `oc debug node`, and `oc` is not run for this command. Register
each EDPM node in `config.yaml` with the role `edpm`; a node without that
role (for example an OpenShift or control plane node) is refused with
`ostack node: node is not an EDPM node (role 'edpm') for rhoso` before any
ssh (the node name and check are not echoed):

```yaml
platform: rhoso
ssh_user: ostack-ro
nodes:
  - name: edpm-compute-0
    address: 192.0.2.31
    roles: [edpm]
  - name: edpm-compute-1
    address: edpm-compute-1.example.test
    roles: [edpm]
```

The role value is case-sensitive: only `edpm` (lower case) marks an EDPM
node; `EDPM` or `Edpm` does not. Install the node wrapper on each EDPM node
as described in
[`node-wrapper/INSTALL.md`, RHOSO 18 EDPM compute nodes](node-wrapper/INSTALL.md#rhoso-18-edpm-compute-nodes)
(steps 1 to 5 only, `nova` log ACL only, no sudoers file; not verified in a
lab). The ssh options, output limits,
redaction, text/`--json` format and exit codes are the same as for
[`ostack node`](#ostack-node) on RHOSP. `ostack logs --node` works on rhoso
only for `nova-compute` (EDPM nodes); `ostack cp-health --node` is still not
supported for rhoso.

### `ostack logs` on RHOSO

With `platform: rhoso` (or `auto` with a detected RHOSO), `ostack logs <service> [--req-id ID] [--since 1h]`
reads the logs of the service's control plane pods with fixed, read-only
calls run by the agent itself: one `oc get pods --namespace=openstack
--selector=<label> -o json`, then one `oc logs <pod> --namespace=openstack
--container=<c> --since=<N>s --tail=2000` per pod (at most 16 pods; argument
lists, no shell, checked by the read-only `oc` guard; never `oc exec`/`oc rsh`,
no ssh, no `nodes` needed in `config.yaml`). Only the pod name, phase and
container names are read from the pod list. The output format, the 40-line
limit, `--json`, the `--req-id`/`--since` rules and the default `1h` window
note are the same as for [`ostack logs`](#ostack-logs) on RHOSP; the node
column holds the **pod name**. `--req-id` is filtered by the agent, not by
`oc`.

- `<service>` (RHOSO list, different from RHOSP): `nova-api`,
  `nova-scheduler`, `nova-conductor`, `placement-api`, `neutron-server`,
  `cinder-api`, `cinder-scheduler`, `glance-api`, `keystone`, plus
  `nova-compute` on EDPM nodes (below). Any other name exits 1 before `oc`
  is called. The pod label selectors and container names follow the
  upstream operators and are not verified in a lab yet.
- `--node` is not supported for these pod services (exit 1 with
  `--node is not supported for rhoso`).

```console
$ ostack logs nova-api --req-id req-aaaaaaaa-1111-4222-8333-000000000001 --since 2h
2026-01-15T10:05:00.100Z | nova-api-0 | nova-api | INFO | nova.osapi_compute.wsgi.server [req-aaaaaaaa-1111-4222-8333-000000000001 ...] 192.0.2.20 "POST /v2.1/servers HTTP/1.1" status: 202 len: 0 time: 0.5
2026-01-15T10:05:01.000Z | nova-api-0 | nova-api | ERROR | nova.api.openstack.wsgi [req-aaaaaaaa-1111-4222-8333-000000000001 ...] Unexpected exception in API method: Traceback (most recent call last):
- | nova-api-0 | nova-api | - | File "/usr/lib/python3.9/site-packages/nova/api/openstack/wsgi.py", line 658, in wrapped
- | nova-api-0 | nova-api | - | raise exception.FictionalFault()
2026-01-15T10:07:00.000Z | nova-api-1 | nova-api | WARNING | nova.compute.api [req-aaaaaaaa-1111-4222-8333-000000000001 ...] fictional warning for the same request
```

Pods without one of the service's log containers are listed as
`skipped (no log): <pod>`, a pod whose `oc logs` failed as
`error: <pod>: oc logs failed (exit N): ...` (exit 0 while another pod was
read), and pods over the limit as `error: pods: N more pods not read
(limit 16)`. Exit code 1: the pod list could not be read or recognized
(`ostack: oc get pods failed (exit N): ...`, `ostack: pod list not
recognized`, ...), every pod failed (stderr `ostack: all pods failed` plus
`error: <pod>: ...` lines), invalid input, or the read-only guard refused an
`oc` call (the argv is never echoed).

#### `nova-compute` on EDPM nodes

Not verified in a lab yet. `ostack logs nova-compute [--req-id ID] [--since 1h]
[--node N]` on RHOSO does not use `oc`: it reads
`/var/log/containers/nova/nova-compute.log` over ssh through the same
[node wrapper](#node-wrapper) as on RHOSP, but only on the `config.yaml`
nodes with the role `edpm` (see the example in
[`ostack node` on RHOSO (EDPM)](#ostack-node-on-rhoso-edpm)); OpenShift and
control plane nodes are never contacted. Without `--node` every EDPM node is
read in config order. The wrapper requests, ssh options, limits, `log_timezone`,
redaction, text/`--json` format and exit codes are the same as for
[`ostack logs`](#ostack-logs) on RHOSP, and the node column holds the config
**node name** (failures say `all nodes failed` / `more nodes failed`).

```console
$ ostack logs nova-compute --req-id req-33333333-cccc-4ddd-8eee-000000000003 --since 2h
2026-01-15T10:00:07.320Z | edpm-compute-0 | nova-compute | WARNING | nova.virt.libvirt.driver [req-33333333-cccc-4ddd-8eee-000000000003 ...] [instance: 00000000-0000-4000-8000-0000000000bb] Timeout waiting for vif plugging callback
2026-01-15T10:00:08.000Z | edpm-compute-1 | nova-compute | ERROR | nova.compute.manager [req-33333333-cccc-4ddd-8eee-000000000003 ...] Fictional second-node error for the same request
- | edpm-compute-1 | nova-compute | - | continuation of the second-node error
2026-01-15T10:00:09.500Z | edpm-compute-0 | nova-compute | ERROR | nova.compute.manager [req-33333333-cccc-4ddd-8eee-000000000003 ...] [instance: 00000000-0000-4000-8000-0000000000bb] Instance failed to spawn: nova.exception.VirtualInterfaceCreateException: Virtual Interface creation failed
```

Exit code 1 before any ssh: `--node` names a node without the role `edpm`
(`ostack logs: node is not an EDPM node (role 'edpm') for rhoso`; the name
is not echoed) or an unknown node, or no node has the role `edpm`
(`no EDPM nodes configured (role 'edpm'); add them to config.yaml`).

## Agent application (ostack-agent)

`ostack-agent` answers questions with an LLM that calls the read-only
`ostack` commands. The `agent:` section of `config.yaml` (see
[`agent:`](#agent-llm-provider-of-ostack-agent)) selects the provider.
Without an `agent:` section, `ostack-agent` is exactly `ostack chat` /
`ostack ask` (Claude Code started directly).

**Persona.** With both providers the model is told that it is
`ostack-agent`, a strictly read-only OpenStack operations assistant that
offers only the `ostack` capabilities (information, control plane health,
logs, request ID tracing, RCA). It answers in the language of the question,
never uses or asks for admin credentials and never suggests widening
permissions; when more access is needed it asks you to run the command
yourself and paste the output. The prompt is a constant in the code
(`ostack_agent/persona.py`): `openai-compat` starts its system prompt with
it, and every `claude` launch (`ostack-agent`, `ostack chat`/`ask`) passes it
as one fixed `--append-system-prompt` argument. It cannot be changed through
`config.yaml`, the environment or the question.

**Banner.** `ostack-agent [chat]` starts with a short banner: an ASCII
"ostack-agent" logo (only when the terminal has at least 80 columns), the
version, the status line (platform, cloud, provider, model; redacted, the
provider key and `base_url` replaced, deploy root and home shown as `.` and
`~`) and a tips line. The full-screen chat (the default) keeps it at the
top of the chat pane (also after `/clear`), follows the terminal width and
shows the tips `/help`, Esc or Ctrl-C (cancel the turn), Ctrl-D twice
(exit), PgUp/PgDn (scroll) and "drag copies". The inline chat
(`OSTACK_AGENT_TUI=inline`) prints it once at the start, for the terminal
width at that time, without the scroll and drag tips. The line-based chat
writes it once on stderr before the first `> ` prompt, never on stdout, with
the tips line `/help for commands, /exit to leave` (the only time the tips
are shown; there is no second ready line). Its status line shows
`agent.model`; a `claude-code` chat without `agent.model` shows
`model: chosen by the Claude CLI` (as `ostack-agent status`), never `-`.
`ostack-agent ask` and `eval` print no banner. No
line is wider than the terminal, and with a non-empty `NO_COLOR` environment
variable the full-screen chat uses no colors.

**Credential line.** Right after the status line the chat banner (both
providers, line-based and full-screen) shows the role class of the cloud
credential, so the operator sees at once which kind of credential the agent
reads with:

```
credential: admin (read-only enforced by ostack-agent)
credential: reader
credential: member
credential: unknown
credential: unknown (run 'ostack-agent doctor')
```

The class comes from one child process per chat, started before the banner
(in the full-screen chat: after the setup succeeded and before the screen
opens, so the terminal may wait up to the timeout before the screen
appears):
the same `<venv bin>/ostack info credential --json` as the `doctor` check
`credential-role` (same minimal environment, nothing inherited), with an
8-second timeout. Only the class is shown, never the credential id, name,
expiry or raw role names. When the child cannot be started, times out,
fails or prints anything unexpected, the line is
`credential: unknown (run 'ostack-agent doctor')` and the chat goes on.
`admin` does not stop the chat: read-only is enforced by `ostack-agent`
itself (argv guard and HTTP guard), but use a reader credential when you
can (step 2). `ask`, `eval`, `status`, `doctor`, `login`, `logout` and
`audit` never run this child, and `ostack-agent status` stays offline. The
line is made once per chat (not refreshed during it) and is shown only in
the banner: never in the status bar or `/export`. The audit log records
only the same class (`credential` of each `question` record of the chat,
see [`ostack-agent audit`](#ostack-agent-audit-audit-log)).

### Choosing and setting up a provider

| | `openai-compat` | `claude-code` |
| --- | --- | --- |
| Who runs the tools | `ostack-agent` itself, in-process: the `ostack` tool allowlist, `load_skill` and `read_reference` | the Claude CLI (`claude -p`); `ostack-agent` only displays its events |
| Needs the `claude` binary and `runtime/claude-settings.json` | no | yes (checked by the preflight) |
| Model | `agent.model`; `/model NAME` switches to a name from `agent.models` | chosen by the Claude CLI; `/model` only shows it |
| `ostack-agent eval` | yes | no (exit 1) |
| Full-screen chat with the `[tui]` extra | yes | yes |
| Endpoint the data goes to | `agent.base_url` | the endpoint configured for the Claude CLI |

**`openai-compat` setup.** Any server with an OpenAI-compatible
`POST {base_url}/chat/completions` API (a hosted service or a model served
inside your network).

1. Add the `agent:` section with `provider: openai-compat`, `base_url` and
   `model` as shown in [`agent:`](#agent-llm-provider-of-ostack-agent).
2. The key is only read from the environment variable whose **name** is in
   `api_key_env` (for example `OSTACK_LLM_API_KEY`). Set it in the session
   of the user `ostack-agent`, never in `config.yaml`: `config.yaml`
   refuses secret-looking keys (such as `api_key:` or `token:`), and
   `api_key_env` accepts only an upper-case variable name, not a key.
   `read -rs` keeps the key off the screen and out of the shell history:

   ```sh
   read -rs OSTACK_LLM_API_KEY    # paste the key, then Enter
   export OSTACK_LLM_API_KEY
   ostack-agent
   ```

3. A local model needs no key (omit `api_key_env`) and may use plain
   `http://` on a loopback address only, for example
   `base_url: http://127.0.0.1:8000/v1` (or `http://localhost:8000/v1`);
   `http://` to any other host is refused, use `https://` there.
4. Proxy: there is no proxy option in `config.yaml`. An `https://`
   `base_url` follows the standard `https_proxy` / `no_proxy` environment
   variables (Python urllib default handling); add the host of an internal
   endpoint to `no_proxy` to reach it directly. A loopback `http://`
   `base_url` never goes through a proxy, so the key never leaves the host
   in clear text.

**`claude-code` setup.**

1. Install the Claude CLI for the user `ostack-agent` (online with the
   official installer by `sudo runtime/setup-runtime-user.sh`, optionally
   `--claude-version stable|latest|X.Y.Z`, or offline with
   `sudo runtime/setup-runtime-user.sh --claude-binary /absolute/path/to/claude`,
   see [step 1](#1-install-on-the-director-or-bastion)) and sign it in
   with `ostack-agent login` (it runs the Claude CLI's own `claude auth
   login`; `ostack-agent login --manual` pastes a token of `claude
   setup-token` instead). The preflight uses
   `~/.local/bin/claude` below the passwd home directory of the running
   user (not `$HOME`), whatever `PATH` is after `runuser -l` or `sudo -iu`;
   only when that path does not exist is `claude` looked up on `PATH`.
   Auto-update of the Claude CLI is disabled (`DISABLE_AUTOUPDATER=1`).
2. Set `agent: provider: claude-code` (`base_url`, `api_key_env` and
   `models` are refused; `timeout_s` is the deadline per run).
3. The preflight is the same as for `ostack ask` (step 7): never root, not
   `stack`, the installed `claude` (or `claude` on `PATH`), `runtime/claude-settings.json`
   byte-identical to this version, no `.claude/settings.local.json`.
4. The model is chosen by the Claude CLI (its own settings);
   `agent.model` and `agent.max_steps` are not passed to `claude`.

### Data egress

**Data leaves the host with every provider: whatever the model sees is sent
to the model endpoint.**

- What is sent: the question, the earlier turns of the chat (questions,
  answers, tool calls and results), every tool output (already redacted),
  the content of every skill file the model loads and the system prompt
  (on `openai-compat` the fixed prompt of `ostack-agent`, on `claude-code`
  the prompt of Claude Code). With `claude-code`, files of the deploy copy
  read with `Read`, `Grep` or `Glob` are sent too; the deploy copy must hold
  no secrets (step 7).
- Redaction (see [Secret redaction](#secret-redaction)) only hides secrets
  such as passwords, `transport_url`, tokens and keys. Hostnames,
  IP addresses, server, project and user IDs and names, and log text **are
  still sent**. Use an endpoint you are allowed to send cloud inventory and
  log lines to.
- With `claude-code`, the Claude CLI may also send its own telemetry or
  session data to its vendor; see the Claude CLI documentation for what it
  sends and how to turn it off.
- Air-gapped sites: use `openai-compat` with a local model, on a loopback
  `http://` address or an internal `https://` endpoint.
- `ostack-agent eval` sends only the scenario content (the question and the
  recorded outputs, from fixtures), the skill files the model loads and the
  system prompt; nothing from your cloud.
- The `ostack` tool commands themselves never contact an LLM provider;
  only the agent sessions do (`ostack-agent`, and Claude Code started by
  `ostack chat` / `ostack ask`).

### Security model per provider

**`openai-compat`:**

- The model has exactly three tools: `ostack`, `load_skill` and
  `read_reference`. There is no shell, no file write and no network tool.
- The `ostack` tool is an in-process allowlist (`agent/tools.py`), not a
  subprocess: it runs only these subcommands: `detect`, `info`, `events`,
  `logs`, `cp-health`, `node`, `os`. `chat` and `ask` are refused at any position,
  and shell metacharacters and control characters are refused although no
  shell is involved. Every command then goes through the same `readonly`
  guard, argument checks and redaction as the CLI, and ssh to the nodes
  reaches only the node wrapper. `os` (for example
  `["os", "port", "show", "<id>"]`) starts the `openstack` CLI only after the
  guard accepted the (resource, action) pair and the options, with the same
  fixed environment, 60 second timeout and 403/404 messages as `ostack os`.
- `load_skill` and `read_reference` read only `.md` files below
  `<deploy_root>/.claude/skills`; symlinks are refused below the skills
  root (checked component by component before opening), and the content is
  size-capped and redacted.
- The runtime profile `runtime/claude-settings.json` is **not** used on
  this path (it applies only to the Claude CLI).
- The main boundary is the OS user `ostack-agent` (step 1).

**`claude-code`:**

- The Claude CLI runs the tools under the permission profile
  `runtime/claude-settings.json`, passed with `--settings`; the preflight
  refuses to start unless the profile is a regular file whose sha256 equals
  this version.
- The profile is not an "`ostack` only" allowlist: Claude Code also runs
  its own built-in read-only commands inside the deploy copy (see
  [step 7](#7-run-the-agent)).
- Claude Code merges the profile with other settings files, among them
  the user settings `~/.claude/settings.json` of `ostack-agent`, which can
  allow again what the profile does not. The preflight refuses a
  `.claude/settings.local.json` (and a `.claude/settings.json` that is not
  an exact copy of the profile) in the deploy root, but only warns about a
  user-level `~/.claude/settings.json` that could widen the permissions or
  cannot be parsed (the keys the Claude CLI writes itself, `theme`,
  `autoUpdatesChannel` and `spinnerTipsEnabled`, give no warning with the
  values the CLI writes; any other key or value does); keep no allow rules
  there (see
  [step 7](#7-run-the-agent)).
- Every `ostack` command still goes through the `readonly` guard, and ssh
  to the nodes reaches only the node wrapper.
- The main boundary is the OS user `ostack-agent` (step 1); the profile is
  the second layer on top of it.
- `ostack-agent` only displays the events `claude` reports (cleaned and
  redacted); it runs no tool itself on this path.

**Both providers:**

- Nesting guard: every agent entry point exits 1 when `OSTACK_AGENT_SESSION`
  or `CLAUDECODE` is set, so a session cannot start another one.
- File writes: `openai-compat` gives the model no write tool. On
  `claude-code` the profile denies `Edit`, `Write` and `NotebookEdit`, but
  only while no other settings file (user `~/.claude/settings.json`) allows
  more; the preflight warns about one (see step 7). The only file
  `ostack-agent` writes is the one the operator asks for with
  `/export` (a new file, mode `0600`). The Claude CLI keeps its own session
  data in the home directory of `ostack-agent`.
- No secrets in `config.yaml`: secret-looking keys are refused, the
  provider key comes from the environment variable named by `api_key_env`
  and the OpenStack credential stays in `clouds.yaml`, which the model
  never sees.

## Commands

Two commands are installed:

- `ostack-agent` is the agent application: without arguments (or with
  `chat`) it starts an interactive session, `ostack-agent ask QUESTION`
  asks one question. It is the same launcher as `ostack chat` /
  `ostack ask` below, except that `ostack-agent [chat]` and
  `ostack-agent ask` run the in-process agent when `config.yaml` has
  `agent: provider: openai-compat`, and `ostack-agent ask` renders one
  `claude` stream-json run (`ostack-agent [chat]` a chat of resumed runs,
  full-screen on a terminal with the `[tui]` extra) with
  `agent: provider: claude-code`. `ostack-agent eval` scores the agent on
  recorded scenarios (below); `ostack-agent login` / `logout` store and
  remove the provider token, `ostack-agent status` shows the provider,
  the model and the login state, `ostack-agent doctor` checks the local
  installation and `ostack-agent audit` shows the audit log (below). It has no
  read commands: `ostack-agent detect` (or
  any other tool command, unknown command or unknown option) is a usage
  error (exit 2) with the fixed line `ostack-agent: unknown command (see
  'ostack-agent --help')`; the argument is never repeated, so a token
  pasted in the wrong place is not printed. Every usage error of `chat`,
  `ask`, `eval`, `doctor` and `audit` (an extra argument, an unknown option, an invalid or
  missing option value, `ask` without a question) is the same kind of
  fixed line, for example `ostack-agent chat: invalid arguments (see
  'ostack-agent chat --help')` (exit 2, nothing on stdout); an invalid
  `eval` scenario name (an unknown `eval` option is read as a name) prints
  `ostack-agent eval: invalid scenario name (...)`. Usage errors are
  reported before the nesting check below, before `config.yaml` or the
  token is read and before any process starts.
- `ostack` is the strictly read-only tool that the skills call (the runtime
  profile allows `ostack` without a prompt, never `ostack-agent`). It also
  keeps `ostack chat` and `ostack ask`, which are deprecated: use
  `ostack-agent chat` / `ostack-agent ask` instead.

Inside an agent session (`OSTACK_AGENT_SESSION` or `CLAUDECODE` in the
environment) `ostack chat`, `ostack ask` and `ostack-agent` (every
subcommand, including `login`, `logout`, `status`, `doctor` and `audit`) refuse to start
(exit 1, one line on stderr) before reading `config.yaml`; the read
commands work as usual.

Every read command accepts `--json` (`ostack chat` does not). Output is plain text without colors, at most 40 lines by
default (overflow becomes one `... N more` line); `--json` prints valid JSON
with the same selected fields and no line limit. All output is redacted.
Runtime errors (config problems, cloud not set, resource not found,
invalid ID, API failures) print one short line to stderr and exit with code 1.

| Command | Purpose |
| --- | --- |
| `ostack detect` | platform from `config.yaml`, else detected (RHOSP `/etc/rhosp-release`, then RHOSO by one read-only `oc get openstackcontrolplane`) |
| `ostack info server [id] [--all-projects]` | server list (current project, or every project with `--all-projects`), or details of one server by ID or name |
| `ostack info hypervisor [id]` | hypervisor list, or details of one hypervisor by ID or hostname |
| `ostack info service [id]` | compute service list, or one compute service by exact ID |
| `ostack info agent [id]` | network agent list, or one network agent by exact ID |
| `ostack info port [id] [--all-projects]` | port list (current project, or every project with `--all-projects`), or details of one port by ID or name |
| `ostack info volume [id] [--all-projects]` | volume list (current project, or every project with `--all-projects`), or details of one volume by ID or name |
| `ostack info flavor [id]` | flavor list, or details of one flavor by ID or name with its extra specs (traits, aggregates, resources) |
| `ostack info quota [project_id]` | compute, network and volume quota (limit, in use, reserved) of the current or given project |
| `ostack info credential` | id, name, expiry (`expires_at`, `expires_in`), role class (`admin`/`member`/`reader`/`unknown`) and number of access rules of the application credential the configured `cloud` uses; takes no ID |
| `ostack events server <id>` | instance actions of a server (by ID or name) including request_id |
| `ostack logs <service> [--req-id ID] [--since 1h] [--node N]` | normalized service log search on the configured nodes (RHOSP) or the control plane pods (RHOSO, no `--node`); RHOSO `nova-compute` on the EDPM nodes |
| `ostack cp-health [--node N]` | control plane health verdict: pacemaker, key bundles, containers per controller (RHOSP); control plane and data plane CR status (RHOSO, no `--node`) |
| `ostack node <node> <check>` | whitelisted read-only node check via the node wrapper (RHOSP; RHOSO only on config nodes with the role `edpm`) |
| `ostack os <resource> <list\|show> [args] [--json] [--long]` | one guarded read-only python-openstackclient command, in-process behind the HTTP guard (needs the `[osc]` extra) or the `openstack_cli` binary; allowed pairs in `ostack os --help` |
| `ostack-agent [chat] [--allow-user NAME]` | start the agent interactively; the same as `ostack chat` (`--allow-user` only after `chat`); with `agent: provider: openai-compat` a line-based chat with the in-process agent instead; with `agent: provider: claude-code` a chat of resumed `claude` stream-json runs (full-screen on a terminal with the `[tui]` extra, else line-based) |
| `ostack-agent ask [--json] [--allow-user NAME] QUESTION` | the same as `ostack ask`; with `agent: provider: openai-compat` one turn of the in-process agent instead; with `agent: provider: claude-code` one `claude` stream-json run with rendered tool calls and a redacted answer |
| `ostack-agent eval [NAME ...] [--dir DIR] [--json] [--report]` | score the agent (`openai-compat` only) on recorded fixture scenarios: tool calls are answered from the recordings (never run), the RCA report is scored; exit 0 when all pass |
| `ostack-agent login [--manual]` / `ostack-agent logout` | log in (on a terminal: hands the terminal to `claude auth login`, the Claude CLI stores its own login, checked with `claude auth status`; `--manual` or a non-terminal stdin: a pasted token, never echoed, stored in `~/.config/ostack-agent/provider-token` and passed to `claude` as `CLAUDE_CODE_OAUTH_TOKEN`) / remove that token and run `claude auth logout`; no `config.yaml` needed |
| `ostack-agent status` | provider, model and login state (plus the name of `agent.api_key_env` and `set`/`not set` for `openai-compat`); reads `config.yaml`, the token file and whether the Claude CLI login file exists, runs no process; never prints a token, key, `base_url` or path; exit 1 when `config.yaml` or the stored token cannot be used |
| `ostack-agent doctor [--json]` | read-only installation checks (config, `clouds.yaml` private with the `cloud` entry, the reader credential authenticates through `ostack info quota`, its expiry and role class through one `ostack info credential --json`, runtime profile, RHOSP nodes answer the wrapper `version` over ssh, Claude CLI version and login, `overcloudrc` and sudo isolation, optional extras, `C.UTF-8` locale for the install scripts): one `PASS`/`WARN`/`FAIL` line each plus a summary; only `ostack info quota`, `ostack info credential --json`, `ssh <node> version`, `sudo -n true`, `claude --version` and `LC_ALL=C.UTF-8 /usr/bin/locale charmap` are started, no write; exit 1 when a check fails |
| `ostack-agent audit [--since AGE] [--limit N] [--json]` | the audit log `~/.local/state/ostack-agent/audit.jsonl` (questions and tool calls, never tool output), oldest first, one redacted line per record; read-only, no process; default `--limit 100` |
| `ostack-agent --version` | package version, plus `(commit <hash>)` when the build wrote `src/ostack_agent/BUILD_COMMIT`; no process, no network, no write |
| `ostack chat [--allow-user NAME]` | deprecated (one note on stderr), use `ostack-agent chat`; start the agent (Claude Code) interactively with the read-only runtime profile, after preflight checks |
| `ostack ask [--json] [--allow-user NAME] QUESTION` | deprecated (one note on stderr), use `ostack-agent ask`; ask the agent one question (`claude -p`); the question goes on stdin only |

### `ostack detect`

Shows the platform. `config.yaml` always wins: with `platform: rhosp|rhoso|kolla`
that value is printed with `source: config` and no file is read. With
`platform: auto` (or no config file) detection runs in this order:

1. RHOSP: the local marker `/etc/rhosp-release` (a fixed path; it cannot be
   changed by env vars or options), without network, ssh or subprocess
   calls: at most its first 256 bytes are read, only the first line is
   used, and it counts only if it starts with
   `Red Hat OpenStack Platform release X.Y`. Only the version is shown,
   never the file content. A missing, unreadable, binary or unrecognized
   file is not evidence. When it matches, nothing else is tried.
2. RHOSO: only without a RHOSP marker and only when `oc` is on `PATH`, one
   read-only `oc get openstackcontrolplane --namespace=openstack -o json`
   (the same guarded, namespace-locked call as `cp-health`, 60 second
   timeout, credentials from the runtime user's kubeconfig). RHOSO is
   reported only when it exits 0 and returns at least one
   OpenStackControlPlane; the version is its `status.deployedVersion` when
   that looks like a version (such as `18.0.3`). Nothing else from the `oc`
   output or errors is shown; any failure (no `oc`, timeout, error, no CR)
   gives `unknown`. This probe is not verified in a lab yet: on RHOSO,
   setting `platform: rhoso` in `config.yaml` is still recommended (it
   skips the probe).

Kolla is not detected yet.

```
$ ostack detect
platform: rhosp | source: detected | version: 17.1
evidence: /etc/rhosp-release
$ ostack detect --json
{"platform": "rhosp", "source": "detected", "version": "17.1", "evidence": ["/etc/rhosp-release"]}
$ ostack detect          # RHOSO, no /etc/rhosp-release
platform: rhoso | source: detected | version: 18.0.3
evidence: oc get openstackcontrolplane
```

Exit code 0 when the platform is known (config or detected). When nothing is
detected the output is `platform: unknown | source: none` and the command
exits 1, asking to set `platform` in `config.yaml`. An invalid config exits 1
without echoing config values.

### `ostack info server`

Requires `cloud` in `config.yaml` (a `clouds.yaml` cloud backed by a reader
application credential). The connection is opened lazily with openstacksdk
through a read-only facade that exposes only allowlisted read methods.

```console
$ ostack info server
id                                    name      status   host                   flavor     created
8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515  web-01    ERROR    compute-0.example.com  m1.small   2026-01-15T10:20:11Z
856d90df-eaf4-44c0-abb6-43b2cb86b324  db-01     ACTIVE   compute-1.example.com  m1.large   2026-01-11T08:00:00Z
105ddbe2-5974-4869-a81e-86986fabd8fe  cache-01  SHUTOFF  compute-0.example.com  m1.medium  2026-01-12T08:00:00Z
fe3db324-39a9-4a02-9e21-2e98776208cb  batch-01  BUILD    -                      m1.small   2026-01-13T08:00:00Z

$ ostack info server 8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515
id: 8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515
name: web-01
status: ERROR
task_state: -
vm_state: error
power_state: NOSTATE
host: compute-0.example.com
hypervisor_hostname: compute-0.example.com
flavor: m1.small
image: rhel-9.4-guest (ef2ce75d-5018-4cb6-8239-a6acf1a8eed2)
volumes: web-01-root (5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02)
addresses: storage-net=192.0.2.115; tenant-net=192.0.2.15,198.51.100.25
security_groups: default,web
fault: code=500 message=MessagingTimeout: Timed out waiting for a reply via rabbit://nova:***@ctrl-0.example.com:5672/?ssl=1
created: 2026-01-15T10:20:11Z
updated: 2026-01-15T10:21:03Z
project_id: 3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e
project_name: web-team

$ ostack info server web-01 --json
{"id": "8e4ffc9c-...", "name": "web-01", "status": "ERROR", ...}
```

The list covers the current project. Only the fields shown are printed
(`adminPass`, metadata and the fault traceback are never included).

**`--all-projects` and the list read limit (`server`, `volume`, `port`).**
`ostack info server|volume|port --all-projects` lists every project
(openstacksdk `all_projects=True`, the API's `all_tenants`; for ports
simply no project filter) and adds a `project_id` column to the text and
`--json` rows; without the option the columns stay as shown. It needs a
credential whose policy allows it: a reader credential usually gets the
fixed 403 line below, an admin credential (see `--role admin` under the
credential setup) works. Without `--all-projects` the port list is always
filtered to the current project (`project_id=<current project>`), so an
admin credential does not silently list the ports of every project (a
non-admin credential that used to see ports of another project on its own
networks, such as router interface or DHCP ports, now needs
`--all-projects` for them); when
the current project ID is not known the command stops with
`ostack: current project ID is not available; port list refused` (exit 1,
no list). The server and volume lists without the option are unchanged
(the APIs already return the current project only). `--all-projects` with
an ID, or with any other resource, is refused with
`ostack: --all-projects only applies to the server, volume or port list (no ID)`
(exit 1, before any API call). Project names are not resolved per row.

Every server, volume and port list (with or without `--all-projects`) reads
at most 500 items from the API's list generator. When there are more, the
text output ends with
`... more items not read (limit 500); narrow the query or show one by ID or name`
and `--json` returns an object instead of the plain row array:
`{"servers": [...500 rows...], "truncated": true, "limit": 500}` (key
`volumes` / `ports` for the other lists). A list that was not cut keeps the
plain JSON array.

```console
$ ostack info server --all-projects
id                                    name    status  host                   flavor    created               project_id
8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515  web-01  ERROR   compute-0.example.com  m1.small  2026-01-15T10:20:11Z  3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e
```

The detail view (`ostack info server <ID>` only, never the list) resolves
names with allowlisted read calls of the read-only facade (the image and
identity facades expose only `get_image` and `get_project`).
`security_groups` lists
the unique group names of the server record, sorted, each cleaned like a
looked-up name (one line, redacted, cut at 100 characters). `volumes` and
`security_groups` show at most 50 items; the last one is then a
`... N more` marker (text and `--json`). `volumes` lists the
attached volumes as `name (id)`: one `GET` volume per distinct ID, at most 20
per command; volumes past that, volumes without a name and failed lookups
show the ID only. `flavor` is the name from the server record
(microversion 2.47 and later); when the record only has the flavor ID, one
`GET` flavor gives `name (id)`. `image` works the same way: when the
record only has the image ID, one `GET /v2/images/{id}` (Glance) gives
`name (id)`; a server booted from volume shows `(boot from volume)` without
a lookup. `project_id` always stays the raw ID (stable for `--json`); the
project name goes to the separate `project_name` field right after it, from
one `GET /v3/projects/{id}` (Keystone), and is `-` (`null` in `--json`)
when the lookup fails or there is no project. At most one flavor, one
image and one project lookup are made per command. A failed lookup (not
found, 403 from the policy, any API error) never fails the command and
prints no error text: the field keeps the ID and the exit code stays 0.
Looked-up names are cleaned like every other value (one line, redacted, cut
at 100 characters). IDs taken from the server record are checked like
operator IDs before any lookup. IDs or names are rejected if they start with `-`, contain whitespace, control
characters or any of `/ \ ? # %`, or are longer than 255 characters.

### `ostack info hypervisor` and `ostack info service`

Compute hypervisors and compute services (nova-compute, nova-scheduler,
nova-conductor, ...): the first place to look for "No valid host" errors.
Same `cloud` requirement and ID rules as `ostack info server`. Both APIs are
admin-only under the default Nova policy, so the reader application
credential usually needs a reader role with system scope (or the
deployment's admin-read role); otherwise the command prints one line and
exits with code 1:

```console
$ ostack info hypervisor
ostack: 403: policy denies this for the current credential (final, not retried)
```

Every `ostack info` and `ostack events` command prints this same fixed line
on an HTTP 403 (the policy name and API detail are never shown; `ostack info
quota` shows it on the error line of the refused service). The line names no
role: a 403 is final for whatever role the current credential holds. Whether a reader
may see these APIs is the cloud owner's choice: a system-scoped reader role
or a policy override (see the policy note in the setup section).

```console
$ ostack info hypervisor
id                                    name                   state  status    type  host_ip     running_vms
a3d9e7c2-6b4f-4e1a-9d8c-2b3a4c5d6e71  compute-0.example.com  down   disabled  QEMU  192.0.2.20  9
5f0c2a1e-9b8d-4c7a-8e6f-1a2b3c4d5e60  compute-1.example.com  up     enabled   QEMU  192.0.2.21  3

$ ostack info hypervisor compute-0.example.com
id: a3d9e7c2-6b4f-4e1a-9d8c-2b3a4c5d6e71
name: compute-0.example.com
state: down
status: disabled
type: QEMU
host_ip: 192.0.2.20
vcpus: 48
vcpus_used: 48
memory_mb: 191844
memory_mb_used: 190000
local_gb: 446
local_gb_used: 440
running_vms: 9
service_host: compute-0.example.com
disabled_reason: maintenance

$ ostack info service
id                                    binary          host                   zone      status    state  updated_at                  disabled_reason
c4e8f2a6-1d3b-4f5a-8b7c-9d0e1f2a3b42  nova-compute    compute-0.example.com  nova      disabled  down   2026-01-15T09:12:44.000000  maintenance
0b7d3c51-2f4e-4a6b-9c8d-7e6f5a4b3c21  nova-compute    compute-1.example.com  nova      enabled   up     2026-01-15T10:30:01.000000  -
7a6b5c4d-3e2f-4a1b-8c9d-0e1f2a3b4c64  nova-scheduler  ctrl-0.example.com     internal  enabled   up     2026-01-15T10:30:05.000000  -

$ ostack info service c4e8f2a6-1d3b-4f5a-8b7c-9d0e1f2a3b42 --json
{"id": "c4e8f2a6-...", "binary": "nova-compute", ..., "forced_down": true}
```

Hypervisors are sorted by name, services by host then binary. A hypervisor
can be given by ID or hypervisor hostname; a service only by its exact ID
(use the list to find it). `cpu_info` and other fields not shown are never
printed. On newer microversions (2.88+) Nova no longer reports
vcpus/memory/disk/running_vms; those fields then show `-` (`null` in JSON).
The service record and `--json` rows also carry `forced_down`.

### `ostack info agent` and `ostack info port`

Neutron agents (OVS, DHCP, L3, metadata, ...) and ports. Same `cloud`
requirement and ID rules as `ostack info server`. Listing agents is
admin-only under the default Neutron policy; ports are listed for the
current project only (an explicit `project_id` filter), or for every
project with `--all-projects` (see `ostack info server` above).

Neutron does not refuse the agent list for a caller without the right
policy: it answers with an empty list (seen with `reader` on RHOSP 17.1).
An empty list therefore prints
`(no agents visible; network agents usually need admin, the list may be filtered by policy)`
instead of claiming there are no agents, and `--json` returns
`{"agents": [], "note": "no agents visible; network agents usually need admin, the list may be filtered by policy"}`.
A non-empty list and `ostack info agent <id>` are unchanged (`--json` stays
a list of rows).

```console
$ ostack info agent
id                                    agent_type          host                   availability_zone  alive  admin_state_up  binary
2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c62  Open vSwitch agent  compute-0.example.com  -                  false  true            neutron-openvswitch-agent
3b4c5d6e-7f8a-4b9c-8d0e-2f3a4b5c6d73  DHCP agent          ctrl-0.example.com     nova               true   false           neutron-dhcp-agent

$ ostack info agent 2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c62
id: 2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c62
agent_type: Open vSwitch agent
host: compute-0.example.com
availability_zone: -
alive: false
admin_state_up: true
binary: neutron-openvswitch-agent
topic: N/A
created_at: 2026-01-10 08:00:02
heartbeat_timestamp: 2026-01-15 09:12:40
description: -

$ ostack info port
id                                    name         status  network_id                            device_owner  device_id                             binding_host_id
6e7f8a9b-0c1d-4e2f-9a3b-5c6d7e8f9a01  web-01-port  ACTIVE  9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c11  compute:nova  8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515  compute-1.example.com

$ ostack info port web-01-port
id: 6e7f8a9b-0c1d-4e2f-9a3b-5c6d7e8f9a01
name: web-01-port
status: ACTIVE
...
mac_address: fa:16:3e:00:00:01
fixed_ips: b1c2d3e4-f5a6-4b7c-8d9e-0f1a2b3c4d21=192.0.2.101,c2d3e4f5-a6b7-4c8d-9e0f-1a2b3c4d5e32=fd00::101
admin_state_up: true
binding_vif_type: ovs
binding_vnic_type: normal
security_group_ids: d3e4f5a6-b7c8-4d9e-8f0a-2b3c4d5e6f41,e4f5a6b7-c8d9-4e0f-9a1b-3c4d5e6f7a52
updated_at: 2026-01-15T10:00:00Z

$ ostack info port web-01-port --json
{"id": "6e7f8a9b-...", "name": "web-01-port", ..., "updated_at": "2026-01-15T10:00:00Z"}
```

Agents are sorted by host then binary; an agent is shown only by its exact
ID (use the list to find it). A port can be given by ID or name. A missing
agent or port prints `agent not found` / `port not found` and exits with
code 1. Agent `configurations` (bridge mappings, internal paths) and port
`binding:profile` / `binding:vif_details` are never printed.

### `ostack info volume`

Cinder volumes of the current project (every project with `--all-projects`
and the 500-item read limit, see `ostack info server` above). Same `cloud`
requirement and ID rules as `ostack info server`. `attached_to` lists the server IDs of the
attachments; `host` is the backend host (`host@backend#pool`, admin-only
field, `-` when hidden by policy).

The detail view (`ostack info volume <ID>` only, never the list, which makes
no lookups) resolves names like `ostack info server <ID>`. `attached_to`
lists each distinct attached server once, in attachment order, as
`name (id)`: one `GET` server per distinct ID, at most 20 per command, at
most 50 items (the last one is then `... N more`); servers past the lookup
limit, servers without a name and failed lookups show the ID only.
`attachments` stays one `server_id:device` entry per attachment.
`project_id` stays the raw ID; the project name goes to the separate
`project_name` field right after it (one `GET /v3/projects/{id}`), `-`
(`null` in `--json`) when the lookup fails or there is no project. A failed
lookup (not found, 403, any API error) never fails the command and prints no
error text. Server IDs taken from the volume record are checked like
operator IDs before any lookup; names are cleaned (one line, redacted, cut
at 100 characters).

```console
$ ostack info volume
id                                    name         status     size  volume_type  attached_to                           host
4b5c6d7e-8f9a-4b0c-9d1e-2f3a4b5c6d01  data-01      available  10    tripleo      -                                     hostgroup@tripleo_ceph#tripleo_ceph
5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02  web-01-root  in-use     20    tripleo      8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515  hostgroup@tripleo_ceph#tripleo_ceph
6d7e8f9a-0b1c-4d2e-9f3a-4b5c6d7e8f03  -            error      5     -            -                                     -

$ ostack info volume web-01-root
id: 5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02
name: web-01-root
status: in-use
size: 20
volume_type: tripleo
attached_to: web-01 (8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515)
host: hostgroup@tripleo_ceph#tripleo_ceph
availability_zone: nova
bootable: true
multiattach: false
encrypted: true
attachments: 8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515:/dev/vda
migration_status: success
replication_status: disabled
project_id: 0123456789abcdef0123456789abcdef
project_name: ops-reader
created_at: 2026-01-12T09:00:00.000000
updated_at: 2026-01-12T09:01:30.000000

$ ostack info volume web-01-root --json
{"id": "5c6d7e8f-...", "name": "web-01-root", ..., "updated_at": "2026-01-12T09:01:30.000000"}
```

A volume can be given by ID or name. A missing volume prints
`volume not found` and exits with code 1. Volume `metadata`,
`volume_image_metadata`, `encryption_key_id`, `connection_info`, the
migration `name_id` and raw attachment records (`host_name`,
`attachment_id`) are never printed; attachments are shown only as
`server_id:device`.

### `ostack info flavor`

Nova flavors visible to the current project. Same `cloud` requirement and ID
rules as `ostack info server`. The list never reads extra specs (one API
call, no per-flavor request).

```console
$ ostack info flavor
id                                    name       vcpus  ram_mb  disk_gb  ephemeral_gb  is_public
1a2b3c4d-0000-4000-8000-000000000001  m1.small   1      2048    20       0             true
1a2b3c4d-0000-4000-8000-000000000002  gpu.large  8      32768   80       10            false

$ ostack info flavor gpu.large
id: 1a2b3c4d-0000-4000-8000-000000000002
name: gpu.large
...
swap: 1024
rxtx_factor: 1.0
description: GPU nodes in the gpu aggregate
extra_spec: aggregate_instance_extra_specs:gpu=true
extra_spec: hw:cpu_policy=dedicated
extra_spec: resources:VGPU=1
extra_spec: trait:CUSTOM_GPU_A=required

$ ostack info flavor gpu.large --json
{"id": "1a2b3c4d-...", ..., "extra_specs": {"aggregate_instance_extra_specs:gpu": "true", ...}, "extra_specs_omitted": 0}
```

A flavor can be given by ID or name. A missing flavor prints
`flavor not found` and exits with code 1. Extra specs come inline with the
flavor (compute microversion 2.61 or later) or from
`GET /flavors/{id}/os-extra_specs`. They are printed sorted by key, one
`extra_spec: <key>=<value>` line each, at most 30 (then
`... N more extra specs omitted`; `--json` has `extra_specs_omitted`);
values are redacted and cut at 200 characters, `extra_specs: -` means none.
If the extra specs cannot be read (e.g. 403 from the extra specs policy) the
flavor is still shown with `extra_specs: (unavailable: <short error>)`
(`--json`: `extra_specs` is `null` and `extra_specs_error` holds the error)
and the exit code stays 0. Flavor access lists are not read.

### `ostack info quota`

Quota of one project across compute (Nova), network (Neutron) and volume
(Cinder) in a single table, one row per resource from a fixed allowlist, in
the order compute -> network -> volume. Without an argument the project the
connection is scoped to is used; otherwise pass a project ID (names are not
looked up). Same `cloud` requirement and ID rules as `ostack info server`.
A limit of `-1` means unlimited; a value the API did not return is `-`.
The project is not verified: Nova and Cinder (and usually Neutron) answer an
unknown project ID with the default quotas, so a typo silently shows defaults.

```console
$ ostack info quota
service  resource              limit  in_use  reserved
compute  instances             10     4       0
compute  cores                 20     18      2
compute  ram                   51200  40960   0
compute  server_groups         10     1       0
compute  server_group_members  -1     0       0
compute  key_pairs             100    2       0
network  networks              100    3       0
network  subnets               100    4       0
network  ports                 500    37      1
network  routers               10     1       0
network  floating_ips          50     50      0
network  security_groups       10     2       0
network  security_group_rules  -1     12      0
volume   volumes               10     3       0
volume   gigabytes             1000   35      0
volume   snapshots             10     0       0
volume   backups               10     1       0
volume   backup_gigabytes      1000   20      0

$ ostack info quota 0123456789abcdef0123456789abcdef --json
[{"service": "compute", "resource": "instances", "limit": 10, "in_use": 4, "reserved": 0}, ...]
```

If one service fails (no endpoint, denied by policy, not found), the others
are still shown and the failed service becomes one row with resource
`(unavailable)` and `-` in every value column; its short redacted error is
printed on its own line after the table (`<service>: <error>`, at most 200
characters) so the table stays narrow. In `--json` the row has an extra
`error` field instead. The exit code stays 0. Only when all
three services fail does the command exit with code 1 and one stderr line.

```console
$ ostack info quota
...
network  security_group_rules  -1     12      0
volume   (unavailable)         -      -       -
volume: EndpointNotFound: Could not find requested endpoint for volumev3
```

Only `instances`, `cores`, `ram`, `server_groups`, `server_group_members`,
`key_pairs`, `networks`, `subnets`, `ports`, `routers`, `floating_ips`,
`security_groups`, `security_group_rules`, `volumes`, `gigabytes`,
`snapshots`, `backups` and `backup_gigabytes` are printed; other quota fields
(`injected_file*`, `metadata_items`, `fixed_ips`, `per_volume_gigabytes`,
per-volume-type `gigabytes_<type>`) never are.

### `ostack info credential`

When does the reader credential expire? Shows the application credential the
configured `cloud` authenticates with: the user ID and the application
credential ID are taken from the connection's own token (never from an
argument), then one `GET /v3/users/{user_id}/application_credentials/{id}`
reads it. Keystone lets the owner read its own application credential, so the
reader credential is enough; a policy refusal is reported as the usual 403
line. The command takes no ID (passing one exits 1 without echoing it).
With access rules (path (a) of the setup) the credential needs the `identity`
rule `GET /v3/users/*/application_credentials/*` from
[`access-rules.example.yaml`](access-rules.example.yaml).

Only `id`, `name`, `expires_at`, `expires_in`, `role` and `access_rules` are
printed; `secret`, `roles`, `description`, `project_id` and `user_id` never
are. `role` is the class of the token's role names (Keystone includes implied
roles), taken from the same token without another API call: `admin` when
`admin` is present, else `member` when `member` or `_member_` is, else
`reader` when `reader` is, else `unknown` (exact, case-sensitive names; a raw
role name is never shown). `access_rules` is only the number of access rules
of the credential (`0` without rules, `-` when Keystone's value is not a
list); no path, method or service of a rule is ever shown.
`expires_at` is ISO8601 UTC (`never` when the credential has no expiry,
`unknown` when Keystone's value cannot be parsed; the raw value is not
shown). `expires_in` is the time left (`3d 4h`, `5h 10m`, `42m`, `30s`),
`expired` once it is past, `-` for `never`/`unknown`. `--json` prints one
object with the keys `id`, `name`, `expires_at`, `expires_in`,
`expires_in_seconds` (an integer, negative once expired, `null` for
`never`/`unknown`), `role` and `access_rules` (an integer, `null` instead of
`-`).

```console
$ ostack info credential
id: a1b2c3d4e5f60718293a4b5c6d7e8f90
name: ostack-agent-reader
expires_at: 2027-01-15T08:30:00Z
expires_in: 3d 4h
role: reader
access_rules: 1

$ ostack info credential --json
{"id": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "name": "ostack-agent-reader", "expires_at": "2027-01-15T08:30:00Z", "expires_in": "3d 4h", "expires_in_seconds": 274200, "role": "reader", "access_rules": 1}
```

Exit 1 with one stderr line when the `cloud` does not use an application
credential (`the current cloud credential is not an application credential`,
no second API call), when it is not found (`application credential not
found`), on a 403, or on another API error (redacted, at most 200
characters).

### `ostack events server`

Lists the instance actions of one server (ID or name, current project),
oldest first, so the `request_id` of each action can be followed into the
service logs. Same `cloud` requirement and ID rules as `ostack info server`.

```console
$ ostack events server web-01
start_time                  action  request_id                                user_id                           message
2026-01-15T10:20:11.000000  create  req-0c9b8a7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d  a1b2c3d4e5f60718293a4b5c6d7e8f90  -
2026-01-15T10:20:45.000000  stop    req-9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a  b2c3d4e5f60718293a4b5c6d7e8f90a1  Failed via rabbit://nova:***@ctrl-0.example.com:5672/?ssl=1
2026-01-15T10:20:55.000000  reboot  req-5d0e6c1a-7b2f-4e3d-9a8c-1f2e3d4c5b6a  a1b2c3d4e5f60718293a4b5c6d7e8f90  Error

$ ostack events server web-01 --json
[{"start_time": "2026-01-15T10:20:11.000000", "action": "create", "request_id": "req-0c9b8a7d-...", "user_id": "...", "project_id": "...", "message": null}, ...]
```

The `request_id` column is never shortened. When there are more actions than
fit in 40 lines, the **oldest** actions are dropped and replaced by a
`... N earlier` line right after the header, so the most recent actions stay
visible; `--json` always returns every action. `--json` rows also carry
`project_id`. Per-action events, tracebacks, `details` and hosts are never
printed. A server that does not exist (or is not visible) gives
`server not found` and exit code 1.

### `ostack logs`

Reads one service's logs from the nodes in `config.yaml` over ssh, through
the [node wrapper](#node-wrapper) (protocol requests `tail` / `grep-req`
only), and prints them as normalized lines
`timestamp | node | service | level | message` (UTC, oldest first, merged
across nodes, secrets redacted). This section is about RHOSP; for
`platform: rhoso` see [`ostack logs` on RHOSO](#ostack-logs-on-rhoso).
`platform: rhosp` runs without any version check; `platform: auto` (or no
config file) runs [detection](#ostack-detect) once and continues here only for
a detected RHOSP 17.x (a detected RHOSO takes the
[RHOSO path](#ostack-logs-on-rhoso)). Nothing detected exits 1 with "platform
could not be detected; set 'platform: rhosp' or 'platform: rhoso' in
config.yaml", another RHOSP release exits 1 with "not supported" (set
`platform: rhosp` to override), and `kolla` (explicit or detected) exits 1
with "not supported yet".
At least one node must be configured. ssh runs with `BatchMode=yes` and
`StrictHostKeyChecking=yes`, so the node host keys must already be in
`known_hosts`.

- `<service>`: one of `nova-api`, `nova-compute`, `nova-conductor`,
  `nova-scheduler`, `placement-api`, `neutron-server`, `keystone`,
  `glance-api`, `cinder-api`, `cinder-scheduler`, `cinder-volume`,
  `libvirt`, `ovn-controller`, `ovn-metadata-agent`. The last three are
  compute node logs under `/var/log/containers`:
  `libvirt/virtqemud.log`, `openvswitch/ovn-controller.log` and
  `neutron/ovn-metadata-agent.log` (not verified in a lab yet; the node
  wrapper installer grants read access to `libvirt/` and `openvswitch/`
  where they exist, so on a node without them, such as a controller,
  `libvirt` and `ovn-controller` answer "log not available"). `libvirt` and `ovn-controller` logs have no
  request ids: `--req-id` with one of them exits 1 with "--req-id is not
  supported for this service (its log has no request ids)" before the
  config is read. `ovn-metadata-agent` logs through oslo.log, so
  `--req-id` works for it like for the other services.
- `--req-id`: exactly `req-<uuid>` (case-insensitive); only lines whose
  oslo.log request context carries that ID, plus their continuation lines.
  The node wrapper searches the current log file and its plain rotation
  `<file>.1`; compressed (`.gz`) and older rotations are not searched.
  nova-api can log a stale request ID on a later `OPTIONS /` or `GET /`
  (version discovery) line, so such lines may be unrelated to the request.
- `--since`: `<n>(s|m|h|d)` with n in 1..9999, at most `30d`; default `1h`.
  Without `--req-id` the node wrapper returns the last 5000 lines of the
  current log file; when that file has fewer lines (a log that was just
  rotated, often empty), the rest comes from the end of its plain rotation
  `<file>.1` (oldest first), so a quiet log rotated daily still answers a
  `--since 3d`. Compressed (`.gz`) and older rotations are never read.
  With `--req-id`, always pass a `--since` that covers the action's
  `start_time` (from `ostack events server`): the default window is short on
  purpose and misses older requests.
- `--node`: one node name from `config.yaml` (default: every node).

Log timestamps without a UTC offset (the TripleO default) are read in the
node's `log_timezone` from `config.yaml` (default `UTC`) and converted to
UTC; timestamps with an explicit offset keep it. If the nodes do not run in
UTC (check `timedatectl` on a node), set `log_timezone`, otherwise every
time is shifted by the node offset, `--since` keeps or drops the wrong lines
and timelines across nodes in different zones come out of order.

`--req-id` and `--since` are validated before the config is read, the
service (its list depends on the platform) and `--node` right after; ssh or
`oc` starts only when every argument is valid. Invalid input exits 1 without
echoing it.

```console
$ ostack logs nova-compute --req-id req-33333333-cccc-4ddd-8eee-000000000003
2026-01-15T10:00:07.320Z | overcloud-novacompute-0 | nova-compute | WARNING | nova.virt.libvirt.driver [req-33333333-... ] [instance: ...] Timeout waiting for vif plugging callback
2026-01-15T10:00:08.000Z | overcloud-novacompute-1 | nova-compute | ERROR | nova.compute.manager [req-33333333-... ] Fictional second-node error
- | overcloud-novacompute-1 | nova-compute | - | continuation of the second-node error
2026-01-15T10:00:09.500Z | overcloud-novacompute-0 | nova-compute | ERROR | nova.compute.manager [req-33333333-... ] Instance failed to spawn: ...
skipped (no log): overcloud-controller-0
error: overcloud-controller-1: ssh failed: Host key verification failed.

$ ostack logs nova-compute --since 30m --json
{"records": [{"timestamp": "2026-01-15T10:00:07.320Z", "node": "...", "service": "nova-compute", "level": "WARNING", "message": "...", "request_ids": ["req-..."]}, ...], "skipped": ["..."], "errors": [{"node": "...", "message": "..."}]}
```

Text output keeps the **newest** 39 log lines when there are more, with a
leading `... N earlier lines omitted` line; `(no matching log lines)` when
nothing matched. A `--req-id` search without `--since` that finds nothing
prints `(no matching log lines in the last 1h; use --since to search older
logs)` instead (and `--json` adds the same text as `"note"`): it means older
logs were not searched, not that the request never happened. Nodes without
that log file are listed on one `skipped (no log): ...` line, failed nodes on `error: <node>: <reason>` lines
(at most 5 such lines in total). `--json` returns every record the adapter
kept (at most 5000 lines / 2 MiB per node) with `timestamp` as ISO 8601 UTC
or `null` for continuation lines.
Each log message (text and `--json`) is at most 1000 characters, larger
than the 300-character limit of other commands, so evidence at the end of a
long line (`required_traits=...` in a nova-scheduler `RequestGroup(...)`,
`status: 400 len: ...` in a placement request line) stays visible. A longer
message keeps its head and its tail around one ` ... ` marker (about 70 %
head, 30 % tail); the cut happens after redaction, so no part of a secret
is shown. A line withheld because of escape or control characters near a
possible secret still ends with `[withheld: ...]` and has no tail.
Exit code is 0 when at least one node
answered (also for an empty result or when every node was skipped) and 1 when
every node failed (each node's reason is printed to stderr), or on config or
input errors.

### `ostack node`

Runs one whitelisted read-only check on one node from `config.yaml` over ssh,
through the [node wrapper](#node-wrapper) (protocol request `check <name>`
only; there is no way to run any other command). Platform and node rules are
the same as for `ostack logs` on RHOSP (`platform: rhosp`, or `auto` with a
detected RHOSP 17.x), and the node must be listed in `config.yaml`. On RHOSO
only EDPM data plane nodes are accepted, see
[`ostack node` on RHOSO (EDPM)](#ostack-node-on-rhoso-edpm).

- `<node>`: one node name from `config.yaml`.
- `<check>`: one of
  - `uptime` - uptime and load average,
  - `df` - local filesystem usage (`df -hPl`, 10 s timeout on the node),
  - `free` - memory usage in MiB (`free -m`).

The check name is validated before the config is read or ssh is started;
an unknown check or node exits 1 without echoing it. The wrapper output is
treated as untrusted: at most 64 KiB / 200 lines are read (head kept), each
line has control and escape characters removed, secrets redacted, runs of
whitespace collapsed to one space and is cut at 300 characters.

```console
$ ostack node overcloud-novacompute-0 df
node: overcloud-novacompute-0 | check: df
Filesystem Size Used Avail Use% Mounted on
devtmpfs 4.0M 0 4.0M 0% /dev
/dev/vda4 96G 61G 36G 63% /
/dev/vda3 960M 289M 672M 31% /boot

$ ostack node overcloud-novacompute-0 uptime --json
{"node": "overcloud-novacompute-0", "check": "uptime", "lines": ["10:31:02 up 41 days, 3:12, 0 users, load average: 0.42, 0.51, 0.47"]}
```

Text output has at most 40 lines including the header; longer output ends
with `... N more lines omitted`. `(no output)` is printed when the check
returned nothing. Exit code is 0 on success and 1 when the check fails:
`request rejected by node wrapper` (wrapper exit 2), `ssh failed: <reason>`
(ssh exit 255), `check failed (exit N)` (any other non-zero exit), or ssh
timeout / not found.

### `ostack os`

Runs one read-only `openstack` (python-openstackclient) command with the
reader cloud from `config.yaml` (`cloud`, optional `region`). By default the
command runs inside the `ostack` process with the `[osc]` extra (`pip install
'ostack-agent[osc]'`): the read-only HTTP guard is installed on its API
session before the first request, so only `GET`/`HEAD` and the Keystone
token request (`POST <auth_url>/v3/auth/tokens`) can reach the cloud; any
other request is refused before it is sent and the command fails with
`HTTP request refused by the read-only guard (only GET/HEAD and the Keystone
token request are allowed)` (exit 1). When the optional `openstack_cli` key
is set, that binary runs as a child process instead; that path is only
protected by the argv guard below, not by the HTTP guard, and it is refused
for an admin credential (see below). See
[`openstack_cli` and the `[osc]` extra](#openstack_cli-and-the-osc-extra).

```
ostack os <resource> <list|show> [args] [--json] [--long]
```

Only the `<resource> <action>` pairs of the read-only guard table are
accepted (`server list`, `server show`, `hypervisor list`, `volume show`,
`resource provider usage show`, `stack event list`, `endpoint list`,
`catalog list`, ...). `ostack os --help`
prints the complete list, generated from the same table the guard uses;
`ostack os` without arguments prints it too and exits 2. The command words
must come first; per-command options and arguments follow
(`ostack os server list --long --all-projects`,
`ostack os port list --server <id>`).

`endpoint list` and `catalog list` (list only: `endpoint show`, `catalog
show`, `service list/show` and `region list` are refused) map an API VIP,
for example a stopped pacemaker `ip-<address>` from `ostack cp-health`, to
the services whose endpoint URLs use it. `catalog list` reads the service
catalog of the reader token (no extra API request); `endpoint list` reads
the Keystone endpoint API and may be refused (403) to a project reader by
the cloud policy. Endpoint URLs are redacted like any other output
(`https://user:***@...`, `?token=***`).

Lists are bounded. A `list` result over 500 items is cut to the first 500
(both paths): `--json` then prints `{"items": [...], "truncated": true,
"limit": 500}` (500 items or fewer stay a plain JSON array) and the text
output adds the line `... more items not read (limit 500); narrow the query
(--limit, --marker, filters) or show one by ID or name`. `server list`,
`flavor list`, `image list`, `volume list`, `volume snapshot list` and
`volume backup list` get `--limit 501` appended when no limit is given, so
the server returns at most one item more than is shown (best effort: the
client or the service page size can still differ; the cut at 500 is the
hard bound). A `--limit N` of your own (also `--limit=N` or an abbreviation
down to `--li`) must be 1..500 and given once, otherwise the command is
refused before anything runs with `--limit must be between 1 and 500`
(exit 1). Page with `--marker <last ID shown>`
(`ostack os server list --limit 100 --marker <id>`). `server list` and
`volume list` take `--all-projects`, which needs a credential whose policy
allows reading all projects.

The placement (`resource provider ...`, `trait list`), load balancer
(`loadbalancer ...`) and orchestration (`stack ...`) commands need their
python-openstackclient plugin (`osc-placement`, `python-octaviaclient`,
`python-heatclient`) in the same venv. The `[osc]` extra installs all three
(and the default runtime setup and the offline bundle use that extra); their
clients use the same guarded session, so the HTTP guard applies to them too.
An older install, a venv set up with `--no-extras` plus python-openstackclient
alone, or a wheelhouse built before the plugins were added may lack them.
In-process, a missing plugin is detected from the installed package metadata
(no plugin is imported; an error while reading it counts as missing) and the
command is refused before anything runs with `openstack plugin not
installed: <package>` (exit 1); install that package (or reinstall with the
`[osc]` extra) or use another source. The `openstack_cli` path does not
check this. With a reader credential,
placement reads are usually refused by policy (403) even with the plugin
installed.

Refused before anything runs (exit 1, one line on stderr, the rejected
token is not echoed): any verb that changes state (`create`, `delete`,
`set`, `migrate`, ...), secrets, tokens and consoles (`token issue`,
`credential list`, `secret list`, `console log show`, `server ssh`),
pairs not in the table (`stack show`), every global option (`--os-*`,
`--debug`, `-v`, `--insecure`, ...), `--` and
`-f`/`--format` (the output format is fixed). `--json` and `--help`/`-h`
belong to `ostack` and are never passed to `openstack`; `--long` is
passed through.

In-process, the command gets `--os-cloud`/`--os-region-name` from
`config.yaml` and `-f json`; every `OS_*` environment variable (such as
`OS_PASSWORD`, `OS_CLOUD`) is hidden while it runs, stdin is empty, each API
request has a 60 s timeout and the output is captured (bounded) and never
printed directly. With `openstack_cli`, the child runs with an allowlisted
environment (`OS_CLOUD` from `config.yaml`, nothing inherited such as
`OS_PASSWORD`), working directory `/` (a `clouds.yaml` or `secure.yaml` in
the current directory is never read), a 60 s timeout and `-f json`. On both
paths the JSON is parsed strictly and redacted, and errors are classified the
same way. Text output: a
`show` result as `key: value` lines (all keys, at most 80 lines), a `list`
result as a table whose columns are the keys of the first item (at most 40
rows), `(none)` when empty; long values are cut (a `URL` or `Endpoints`
column at 300 characters, other cells at 60). The text of `catalog list`
has one row per service with the columns `Name`, `Type` and `Endpoints`,
the endpoints as `interface=url` pairs (`public`, `internal`, `admin`
first); its `--json` keeps every field (endpoint and region IDs). Any other shape prints
`unexpected openstack output` and exits 1. `--json` prints the redacted
JSON.

With `openstack_cli` set, every command first reads the role names of the
reader cloud's token (one extra Keystone token request, through the HTTP
guard; Keystone includes implied roles). If the token has the `admin` role
the command is refused before the binary is resolved or run:
`openstack_cli is refused for an admin credential (the HTTP guard cannot
protect a child process); remove openstack_cli from config.yaml` (exit 1).
If the roles cannot be read (authentication or connection error, no role at
all) it fails closed with `cannot verify the credential role; openstack_cli
refused` (exit 1). The default in-process path does not do this check: the
HTTP guard protects it whatever the role.

The role check and the child read the same `clouds.yaml`: before each
command one file is picked from a fixed list, the first that exists of
`$HOME/.config/openstack/clouds.yaml` and `/etc/openstack/clouds.yaml`
(`secure.yaml` the same way from the same two directories; none is fine).
The current directory, `OS_CLIENT_CONFIG_FILE`, `XDG_CONFIG_HOME` and other
`OS_*` variables of the caller are ignored; only those two names in those
two directories count (no `clouds.yml`/`clouds.json`, no `/etc/xdg/openstack`).
Each pinned file must be readable and a YAML mapping (at most 1 MiB), because
openstacksdk would silently skip a broken one and the child would go on to
another location. The role check loads the cloud
only from that file, and the child gets it as `OS_CLIENT_CONFIG_FILE` (and
`OS_CLIENT_SECURE_FILE`), which openstacksdk reads before any other
location. If `HOME` is not set or not absolute, neither directory has a
`clouds.yaml`, or the first one found (or the `secure.yaml`) is a symlink,
not a regular file, unreadable or not a YAML mapping (an empty `secure.yaml`
included), or the entry of `cloud` is missing or uses a vendor profile
(`profile:` or the legacy `cloud:` key, in `clouds.yaml` or `secure.yaml`:
the child would merge a `clouds-public.yaml` profile the role check does not
read), the command fails closed with `cannot verify the
credential role; openstack_cli refused` (exit 1) and nothing runs.

```console
$ ostack os server list
ID                                    Name       Status  Networks                 Image   Flavor
3f2a1c4e-5b6d-4e7f-8a9b-0c1d2e3f4a5b  vm-demo-1  ACTIVE  private=192.0.2.15       cirros  m1.small

$ ostack os flavor show m1.small --json
{"id": "...", "name": "m1.small", "ram": 2048, "vcpus": 1, ...}
```

Errors print one line and exit 1. A `403` from the API prints
`403: policy denies this for the current credential (final, not retried)` (the same line as
`ostack info`): some reads (for example `hypervisor list`, `host list`,
`resource provider list` on default policies) are denied to a reader
credential, and the agent does not retry them with other credentials, whatever
role the current credential holds. A missing resource prints
`404: not found — check the name or ID (list the resource first)`; a
config without `cloud` prints
`openstack: set cloud (the reader cloud name) in config.yaml`. Without
python-openstackclient (and without `openstack_cli`) it prints
`openstack CLI not available: install the [osc] extra (pip install
'ostack-agent[osc]') or set openstack_cli in config.yaml`; an unexpected
client failure prints `openstack client failed unexpectedly`, never a
traceback.

### `ostack cp-health`

For `platform: rhoso` see
[`ostack cp-health` on RHOSO](#ostack-cp-health-on-rhoso); the rest of this
section is about RHOSP.

Summarizes control plane health from the controllers over ssh, through the
[node wrapper](#node-wrapper) (protocol requests `cp pacemaker` and
`cp containers` only). Platform rules are the same as for `ostack logs`
(`platform: rhosp`, or `auto` with a detected RHOSP 17.x; `platform: rhoso`
or a detected RHOSO takes the RHOSO path above). The controllers are the nodes with
`roles: [controller]` in `config.yaml`; without any the command exits 1 with
`no controller nodes configured`. `--node N` checks only that node (it must
be in `config.yaml`; an unknown name exits 1 without being echoed). On every
controller the `ostack-ro` user needs the two sudoers rules from
[node-wrapper/INSTALL.md](node-wrapper/INSTALL.md) (step 6), one for
`crm_mon --one-shot --inactive` and one for `podman ps --all --format ...`.
`--node` also accepts a node without the `controller` role; it then only
asks that node, and if it has no pacemaker or sudoers rules the checks fail
and the verdict is `UNKNOWN` or `DEGRADED`, never `OK`. With `--node` the
container check covers only that node, so `OK` means "cluster-wide pacemaker
view healthy and this node's containers healthy", and the controller count
check below is skipped.

```console
$ ostack cp-health
overall: DEGRADED
pacemaker (from overcloud-controller-0): quorum yes | dc overcloud-controller-1 | maintenance no
nodes: online overcloud-controller-0,overcloud-controller-1,overcloud-controller-2 | offline - | standby - | other -
galera-bundle: 3/3 healthy
rabbitmq-bundle: 2/3 healthy | unhealthy: rabbitmq-bundle-2 Stopped
haproxy-bundle: 3/3 healthy
openstack-cinder-volume: 1/1 healthy
failed actions: rabbitmq-bundle-2_monitor_60000 on overcloud-controller-2 'not running' (7): ...
containers overcloud-controller-0: running 41/42 | unhealthy nova_scheduler
containers overcloud-controller-1: running 42/42
error: overcloud-controller-2: containers: ssh failed: Connection timed out

$ ostack cp-health --json
{"overall": "DEGRADED", "controllers": {"configured": 3, "online": 3}, "pacemaker_node": "...", "pacemaker": {"parsed": true, "quorum": true, ..., "failed_actions": {"items": ["..."], "omitted": 0}, "failed_fencing": {"items": [], "omitted": 0}, "truncated": false}, "containers": [{"node": "...", "total": 42, "running": 41, "unhealthy": {"items": ["nova_scheduler"], "omitted": 0}, "starting": {"items": [], "omitted": 0}, ...}], "errors": [{"node": "...", "message": "..."}]}
```

The first line is the verdict:

- `OK` only when the `crm_mon` output was read completely (no line cut
  either), pacemaker reports quorum and at least one online node, without
  `--node` at least as many online nodes as controllers in `config.yaml`
  (count only: `crm_mon` names may differ from the ssh aliases; more online
  is fine), no maintenance mode, no offline, standby or other-state node (a
  node name that is not valid there is shown as `node-?`; an invalid name in
  the `Online` list is dropped), the three required bundles (galera,
  rabbitmq, haproxy) present (`missing bundles:` lists only these), the
  optional bundles (redis, ovn-dbs; RHOSP 17.1 may run without them) judged
  only when present, every required or present optional bundle with at
  least one instance, every bundle healthy (unhealthy bundles are listed first, so a hidden one
  shows as `bundles: N more not shown (M unhealthy)` with M > 0), no stopped
  resource (an unhealthy instance under `Full List of Resources:` or
  `Inactive Resources:`, an unhealthy clone instance, or a clone with a
  `Stopped: [ ... ]` / `Stopped (disabled): [ ... ]` list, shown as
  `<clone> stopped on N node(s)` / `<clone> stopped (disabled) on N node(s)`; a clone header tagged `unmanaged`,
  `disabled`, `blocked`, `failed` or `maintenance`, any other list state, a
  list outside a known clone (`clone-?`) or an unparseable clone line also
  counts; one exception: the `Stopped: [ ... ]` list of
  `compute-unfence-trigger-clone` (Instance HA, runs only on compute nodes)
  is ignored when every name in it is a full cluster node from the
  pacemaker `Online` list, i.e. a controller; a stop on a compute/remote,
  guest, offline, standby or unknown node, `Stopped (disabled)`, an
  unhealthy header tag or a `FAILED` instance of it still counts), no offline remote or guest node
  (`RemoteOFFLINE` / `GuestOFFLINE`; online ones are not listed and do not
  count as cluster nodes), no failed action and no failed or pending fencing
  action (in those sections a line not starting with `* ` continues the
  previous item, as with pacemaker 2.0 `last-rc-change=...` lines; before
  the first item it counts as one `unrecognized` item), every checked
  controller returned a complete, non-empty container list (`| no containers`
  otherwise) without unhealthy, `(starting)`, non-zero exited, other-state or
  malformed entries, every leftover bundle replica container explained by
  pacemaker (see below), and no check failed;
- `UNKNOWN` when no controller returned a usable `crm_mon` view
  (`pacemaker: unavailable` or `pacemaker (from N): unrecognized output`);
- `DEGRADED` otherwise.

Then come the pacemaker line, node states,
`controllers: M online < N configured` (only on a shortfall; JSON always has
`"controllers": {"configured": N, "online": M}`, with `configured` the
number of checked nodes with `--node` and `online` null without a pacemaker
view), one line per bundle,
`missing bundles:` / `stopped:` / `failed actions:` / `fencing:` (only when
not empty; pending fencing actions start with `pending: `), one
`containers <node>:` line per controller (empty parts omitted; containers
still in their first health check show as `starting a,b`, JSON `starting`;
leftover bundle replica containers show as `leftover a,b`, JSON
`bundle_leftover`) and
`error: <node>: <check>: <reason>` lines (at most 5, the last one
`error: N more errors` on overflow). At most 2000 lines / 512 KiB of each
`crm_mon` / `podman ps` output are read, each line up to 2000 characters
after cleaning (so a long clone list such as `* Stopped: [ ... ]` is still
read); when more was cut, or a line was longer, the pacemaker or
container line ends with `| output truncated` (`"truncated": true` in JSON)
and the verdict cannot be `OK`. Long lists end with
`(+N more)`; text output has at most 40 lines. The pacemaker view is read
from the first controller with quorum: when no controller reports quorum
(for example during a split or with the cluster stopped), `crm_mon` is asked
on **every** controller in turn, one ssh call each, before giving up. Exit
code is 0 for `OK` and `DEGRADED` (and `UNKNOWN` with container results);
it is 1 (output still printed) for `UNKNOWN` with no container result at
all, when every check failed (each node's reason on stderr), or on config
errors.

Leftover bundle replica containers: pacemaker runs one replica of a bundle
per node, so a controller may also hold other replica containers of that
bundle that are not running. A container is such a leftover only when its
name is `<name>-bundle-<N>` or `<name>-bundle-podman-<N>` (N up to 3 digits)
and its status is exactly `Created` or `Exited (0) ...`; any other state of
it (`Paused`, `Exited (1)`, unhealthy, ...) is judged as before. Leftovers
are always listed (`| leftover ...`), and they do not block `OK` only when
the `crm_mon` view was parsed and not truncated, no leftover was left out of
the list (`(+N more)`), and each one either belongs to a bundle pacemaker
reports fully healthy (`H/T healthy` with H = T > 0) with replica index N < T,
or belongs to an optional bundle (redis, ovn-dbs) that is absent from the
pacemaker output while no bundle was left out of the view. Where pacemaker
runs that replica is not compared with the ssh node name. Any other leftover
(required bundle missing, unknown bundle, unhealthy bundle, index out of
range) keeps the verdict `DEGRADED`.

### `ostack chat` and `ostack ask`

Deprecated: use `ostack-agent chat` and `ostack-agent ask`. Both still work
unchanged, but first print one note on stderr (never on stdout), for
example `ostack chat: note: deprecated, use 'ostack-agent chat'`;
`ostack-agent` never prints it, also not when it falls back to these
commands.

Operator launcher for the runtime agent. `ostack-agent` (no arguments),
`ostack-agent chat` and `ostack-agent ask` run exactly these commands
(only without an `agent:` section with `provider: openai-compat` or
`provider: claude-code`, see below). Both run the same preflight checks
first and refuse to start (one line on stderr, exit code 1) when any fails:
running as root (euid 0) or as the TripleO `stack` user, deploy root
(`deploy_root` in `config.yaml`, default `~/ostack-agent`) or its
`.claude/skills` missing, `runtime/claude-settings.json` missing, a symlink
or not byte-identical to this version (sha256), a
`.claude/settings.local.json` present, a `.claude/settings.json` that is a
symlink or not byte-identical to the profile (an exact copy is allowed), an
installed `~/.local/bin/claude` that is unusable, or no `claude` at all.
`claude` is `~/.local/bin/claude` below the passwd home directory of the
running user (never `$HOME`, so a different `PATH` after `runuser -l` or
`sudo -iu` does not matter); it may be a symlink (the official installer
links into `~/.local/share/claude/versions/`) but must then resolve to a
regular, executable file, else the launch is refused instead of falling back
to another `claude`. Only when that path does not exist is `claude` looked
up on `PATH` (the venv `bin` is put first on `PATH`). An invalid
`config.yaml` also exits 1. A `~/.claude/settings.json` of the running user
that could widen the permissions (or cannot be checked) only prints a
warning on stderr. `OS_PASSWORD`, `OS_TOKEN`, `OS_AUTH_TOKEN`,
`OS_APPLICATION_CREDENTIAL_SECRET` and `OS_CLIENT_SECRET` are removed from
the environment of `claude`, with one stderr warning that names them (never
their values); `OS_CLOUD` and all other variables are passed on, and
`OSTACK_AGENT_SESSION=1` is added (the nesting guard: with it, or with
`CLAUDECODE`, already set, both commands exit 1 before any other check).
`DISABLE_AUTOUPDATER=1` is always set (overriding an inherited value), so the
Claude CLI never updates itself during a session.

- `ostack chat` replaces itself with `claude --settings
  <deploy-root>/runtime/claude-settings.json`, started in the deploy root.
- `ostack ask QUESTION` runs `claude -p --settings <profile>` in the deploy
  root (`--json` adds exactly `--output-format json`). The question is sent
  on stdin, never as an argument, so it can never become a `claude` option.
  The answer is printed unchanged and `claude`'s exit code is returned
  (killed by a signal: 128+N; Ctrl-C: 130). An empty question or one longer
  than 8000 characters exits 2 without running `claude`.

There are no passthrough options and no environment variable adds `claude`
arguments. `--allow-user NAME` (lab tests only) lifts the `stack` refusal for
that exact user name and prints a warning; it never allows root.

```
$ ostack chat
$ ostack ask "why is vm1 in ERROR?"
$ ostack ask --json "which hypervisors are down?"
$ ostack ask -- "-p is a flag; what does it do?"   # question starting with '-'
```

`ostack --version` and `ostack-agent --version` print the installed version.

### `ostack-agent ask` with `openai-compat`

With `agent: provider: openai-compat` in `config.yaml` (see
[`agent:`](#agent-llm-provider-of-ostack-agent)), `ostack-agent ask
QUESTION` does not start `claude`. It runs one bounded turn of the
in-process agent: the model gets a fixed system prompt (read-only, load the
relevant skill first, quote tool output as evidence, refuse change
requests, do not guess) and three tools: `ostack` (the read-only commands
above, run in-process; `chat`/`ask`, unknown subcommands, shell and control
characters are refused), `load_skill` and `read_reference` (only the
markdown files below `<deploy_root>/.claude/skills`, no symlinks). The turn
stops after `max_steps` model calls or `timeout_s` seconds.

```
$ export OSTACK_LLM_API_KEY=...        # the variable named by agent.api_key_env
$ ostack-agent ask "is the control plane healthy?"
provider: openai-compat, model: example-model
> load_skill check-control-plane
  exit_code 0, 120 lines
  ... Loading the health check first.
> ostack cp-health
  exit_code 0, 14 lines
The control plane is healthy: ...
```

- stderr: one header line (provider and model; never `base_url`), then one
  line per tool call (`> ostack <argv>`, `> load_skill <name>`,
  `> read_reference <path>`) and its exit code and line count. Text the
  model writes in a step that then calls a tool is progress, not the
  answer: it is printed as one `  ... <text>` line before that step's first
  tool line. Tool output itself is not printed. Every line is cleaned of
  escape and control characters, redacted and capped at 200 characters.
- stdout: only the final answer (the text of the last step), printed once
  when the turn ends (cleaned and redacted as a whole; no live streaming
  yet); progress text never goes to stdout. `--json` prints one object
  with exactly `text`, `stop_reason`, `steps` and
  `usage` (`input_tokens`, `output_tokens`).
- The key and the full `base_url` are never printed; any line that would
  contain them has them replaced by `***`.
- stderr lines have the key and `base_url` replaced before the 200
  character cut, so a key is never shown in part; a blank answer prints
  nothing.
- Exit codes: 0 when the model answered; 1 when the turn stopped otherwise
  (`ostack-agent: turn stopped (max_steps|timeout|error)`, a provider error
  shows only its type), for preflight, config or provider setup errors
  (for example the key variable not set; only its name is shown) and when
  the output cannot be written (for example a closed pipe; no traceback);
  2 for an empty question or one longer than 8000 characters (not echoed;
  use `--` before a question starting with `-`); 130 on Ctrl-C.
- Preflight: the same user checks as `ostack ask` (never root, not `stack`
  unless `--allow-user stack`), and the deploy root and its
  `.claude/skills` must exist. `claude` and `runtime/claude-settings.json`
  are not needed on this path: the read-only boundary is the tool allowlist
  in code, the `readonly` guard, the node wrapper and the OS user.

**Data leaves the host.** The question, every tool output (already
redacted) and the content of every skill file the model loads are sent to
the `base_url` endpoint. Use an endpoint you are allowed to send cloud
inventory and log lines to (for example a model served inside your network).

Without an `agent:` section, and when `config.yaml` is invalid,
`ostack-agent ask` is exactly `ostack ask`; with `provider: claude-code` see
[`ostack-agent ask` with `claude-code`](#ostack-agent-ask-with-claude-code).
`ostack ask` and `ostack chat` always use `claude` unchanged.

### `ostack-agent ask` with `claude-code`

With `agent: provider: claude-code` in `config.yaml`, `ostack-agent ask
QUESTION` runs one `claude -p --settings <deploy-root>/runtime/claude-settings.json
--output-format stream-json --verbose` process in the deploy root and
renders its stream like the `openai-compat` path. The tools are run by the
Claude CLI itself under `runtime/claude-settings.json` (the runtime profile:
only `Bash(ostack:*)` and reads of the deploy copy), **not** by the
in-process tool allowlist of the `openai-compat` path; `ostack-agent` only
displays what `claude` reports.

```
$ ostack-agent ask "why is server <id> in ERROR?"
provider: claude-code, model: <model reported by claude>
  ... Checking the server first.
> ostack info server <id>
  exit ok, 12 lines
  ... The server is in ERROR; checking its actions.
> ostack events server <id>
  exit ok, 6 lines
The server is in ERROR because ...
```

- Preflight: exactly the checks of `ostack ask` (never root, not `stack`
  unless `--allow-user stack`, installed `~/.local/bin/claude` or `claude`
  on `PATH`, profile byte-identical,
  no `.claude/settings.local.json`) before any process starts; a failure
  prints one line on stderr and exits 1. The environment of `claude` is the
  one of `ostack ask` (venv `bin` first on `PATH`, `OS_PASSWORD` and the
  other OpenStack secret variables removed, with a warning naming them,
  `DISABLE_AUTOUPDATER=1`).
- The question goes on stdin only, never as an argument (use `--` before a
  question starting with `-`); an empty question or one over 8000
  characters exits 2 without being echoed.
- stderr: one header `provider: claude-code, model: <model>` (never the
  session id or the working directory), one line per tool use (`> <command>`
  for `Bash`, `> <tool> <input>` for other tools) and one line per result
  (`  exit ok|error, N lines`). Each text block `claude` writes before a
  tool use is progress: one `  ... <text>` line before that tool line.
  Tool output itself is not printed. Every line is cleaned of escape and
  control characters, redacted and capped at 200 characters. The stderr of
  `claude` itself is discarded (never shown).
- stdout: only the final answer, printed once after the run (cleaned and
  redacted as a whole; no live streaming): the text blocks after the last
  tool use, joined by a blank line (all text blocks when no tool was used;
  the last text block when none follows the last tool use, so the answer
  is never lost). `--json` prints one object with exactly
  `text` (the same final answer), `stop_reason` (`done`, `error` or `timeout`), `steps` (the number
  of turns `claude` reports, 0 if none) and `usage` (`input_tokens`,
  `output_tokens`); no session id, working directory or model. Only when
  the run stopped on a message of the Claude CLI itself (login, usage
  limit, provider error, see "Provider messages" below) the object also
  has `error` with that fixed neutral message; `text` then holds only an
  answer the model wrote before that message, and is usually empty.
- The run is stopped after `agent.timeout_s` seconds. `agent.model` and
  `agent.max_steps` are not passed to `claude` on this path.
- Exit codes: 0 when `claude` reports success; 1 when the run timed out,
  `claude` exited non-zero, its output ended early or was invalid, or it
  reported an error (any partial answer is printed first, then
  `ostack-agent: turn stopped (error|timeout): <reason>` on stderr), for
  preflight errors and when the output cannot be written; 130 on Ctrl-C
  (the `claude` process is ended and reaped); 129 when the terminal or SSH
  connection closes (`HUP`) and 143 on `TERM`: as with Ctrl-C, `claude`
  and the `ostack`/`ssh` commands it started are ended and reaped and
  `ostack-agent: interrupted` is written to stderr if it still can be. A
  `HUP` that is ignored when the run starts (`nohup`) stays ignored.
- The session is not kept: every `ask` starts a new Claude session.
- A non-`Bash` tool line (`Read`, `Glob`, `Grep`, ...) shows an absolute
  path under the deploy root as `./...` and under `$HOME` as `~/...`.

**Data leaves the host** as with `ostack ask`: Claude Code sends the
question, the tool output and the loaded skill files to its configured
model endpoint.

### `ostack-agent chat` with `claude-code`

With `agent: provider: claude-code`, `ostack-agent` (no arguments) and
`ostack-agent chat [--allow-user NAME]` start a chat whose questions are
turns of one Claude session: full-screen on a terminal when the `[tui]`
extra is installed (see **Full-screen claude-code chat** below), otherwise
line-based (prompt `> ` on stderr, with the same stderr-only spinner as
the line-based `openai-compat` chat while a turn runs). Each turn
is one `claude -p ... --output-format stream-json --verbose` run, rendered
exactly like [`ostack-agent ask`](#ostack-agent-ask-with-claude-code); the
header `provider: claude-code, model: ...` is printed once per chat. After
a turn in which the model reported by `claude` is first known or differs
from the one shown last, one line `model: <model>` (cleaned, redacted,
deploy root and home shown as `.` and `~`) goes to stderr; a turn with the
same model writes nothing more. The spinner stops before the answer is
printed. As on that path, the tools are run by the Claude CLI itself under
`runtime/claude-settings.json`, not by the in-process allowlist.

- The preflight of `ostack ask` and the clean environment are made once,
  before the first prompt; a failure prints one line and exits 1 without
  reading any input or starting `claude`.
- Resume: the first turn starts a new Claude session; every later turn
  adds `--resume <session id>` of the last turn that completed (the id is
  kept in memory only and never printed). A turn that fails (non-zero
  exit, output ended early or invalid, an error `result`, timeout after
  `agent.timeout_s`) prints `ostack-agent: turn stopped (...)`, and the
  next turn resumes the last good session again. The question always goes
  on stdin, never as an argument.
- Commands: `/help`, `/clear` (forget the session and the shown history:
  the next question starts a new Claude session), `/export [FILE.md]`,
  `/model`, `/exit`, `/quit` or Ctrl-D (exit 0). `/model` (with or without
  a name) prints `model: <model reported by claude>` (`-` before the first
  turn) and that the model is chosen by the Claude CLI and cannot be
  changed here; it starts no `claude` process and changes neither the
  session nor the `/export` history. Any other `/...` line prints
  `unknown command`; an invalid question is refused without being echoed
  and the chat goes on.
- `/export [FILE.md]` follows the same file rules as the
  [`openai-compat` chat](#ostack-agent-chat-with-openai-compat) (new file
  only, mode `0600`, never overwritten, default
  `ostack-agent-YYYYMMDDTHHMMSSZ.md` in the current directory, only a
  leading `~/` expanded, the path never echoed, the same messages). The
  file holds what the chat showed, not the Claude session: per turn the
  question, each tool call as its input summary, each tool result as
  `status: ok|error` plus the redacted (and size-capped) tool output, the
  answer as printed, and `turn stopped (<reason>)` for a turn that
  stopped. The deploy root and `$HOME` are written as `.` and `~`; the
  session id, the working directory, the tool list of `claude` and its
  stderr are never written. A turn interrupted with Ctrl-C is not
  recorded; above the chat limits the oldest whole turns are left out
  (`... N earlier messages omitted`). The header holds platform,
  `provider: claude-code`, the model reported by `claude` and the export
  time. `/export` starts no `claude` process.
- Ctrl-C during a turn ends that turn (`claude` is ended and reaped, the
  session id is unchanged) and the chat goes on; Ctrl-C at the prompt exits
  130. When the output cannot be written the chat exits 1.
- `claude` runs in its own process group: Ctrl-C, a timeout or a cancel
  ends the whole group, including the `ostack`/`ssh` commands it started
  (the same for `ostack-agent ask`).
- Closing the terminal or SSH connection (`HUP`) or a `TERM` ends the
  running turn the same way and then the whole chat (no further input is
  read), with exit code 129 (`HUP`) or 143 (`TERM`).

**Full-screen claude-code chat.** When stdin and stdout are both a
terminal and the optional extra is installed
(`pip install 'ostack-agent[tui]'`), the claude-code chat opens the same
screen (full screen by default, `OSTACK_AGENT_TUI=inline` for the
inline mode) as the
[`openai-compat` chat](#ostack-agent-chat-with-openai-compat): the
conversation (tool uses and results as collapsed blocks), a grey status
line under the input box
(`platform: ... | cloud: ... | provider: claude-code | model: ...`, the
configured model or `-` until `claude` reports its model, then that model;
the deploy root and `$HOME` shown as `.` and `~`)
and the input (one line, more with Alt+Enter). The same preflight and environment as the line-based
chat run before the screen opens; a setup error prints the same fixed
message and exits 1 without opening the screen, and preflight warnings
(and the notice of OpenStack secret variables not passed to `claude`) go
to stderr first.

- Enter sends the line; Esc or Ctrl-C cancels the running turn (`claude`
  and its process group are ended and reaped, the session id is unchanged)
  and shows the note `cancelled - back to the input`; with no turn running
  Esc does nothing and Ctrl-C leaves with exit code 130; Ctrl-D on an empty
  input asks `press Ctrl-D again to exit` and a second Ctrl-D right after
  it leaves with exit code 0; Ctrl-T opens or closes the last tool block.
- Tool calls are shown as the same compact lines as on the `openai-compat`
  screen (`> <command>  <duration>  exit ok|error, <N> lines`, failed ones
  in their own style); there is no separate "refused" style here.
- The input works as on the `openai-compat` screen: Alt+Enter for a line
  break, Up/Down for the in-memory input history (kept by `/clear`, never
  written to a file), the same input box and slash menu, and a grey
  example question on an empty input.
- While a turn runs, the last line shows the same progress line as the
  `openai-compat` screen (spinner, elapsed time, `thinking...`,
  `running: <redacted command>` or `writing the answer...`).
- After a turn finishes, the status bar adds the same statistics as the
  `openai-compat` screen (`last: <duration> | tokens: <in> in / <out> out`,
  the token counts reported by `claude` for that turn, left out when it
  reported none); `/clear` removes them.
- `/help`, `/clear`, `/export [FILE.md]`, `/model`, `/exit` (or `/quit`)
  work as in the line-based chat above; their messages are shown as notes.
  `/model` (with or without a name) shows the model reported by `claude`
  (or `-`) and that it cannot be changed here; no turn is started.
- `/copy [FILE.md]` works as on the `openai-compat` screen (OSC 52 or a new
  file; see below).
- On every way out (`/exit`, Ctrl-C, Ctrl-D, an error, `HUP`/`TERM` with
  exit code 129/143) the session is closed: no new turn can start and a
  running `claude` is ended and reaped with its whole process group.

Without a terminal the chat is line-based exactly as before; on a terminal
without the extra it is line-based after the one-line hint shown in the
[`openai-compat` chat](#ostack-agent-chat-with-openai-compat).

**Data leaves the host** as with `ostack chat`: Claude Code sends every
question, the earlier turns of the session, the tool output and the loaded
skill files to its configured model endpoint.

### `ostack-agent chat` with `openai-compat`

With `agent: provider: openai-compat`, `ostack-agent` (no arguments) and
`ostack-agent chat [--allow-user NAME]` start a chat with the same
in-process agent, preflight, tools and output rules as
[`ostack-agent ask`](#ostack-agent-ask-with-openai-compat). Each question is
one turn; the conversation (questions, answers and tool results) is carried
to the next turn.

**Full-screen chat.** When stdin and stdout are both a terminal and the
optional extra is installed, the chat opens on the terminal (full screen
by default, see below):

```
pip install 'ostack-agent[tui]'    # adds prompt_toolkit
```

Full screen by default (R5-7), like Claude Code: the chat takes the
terminal's alternate screen and captures the mouse, so the mouse wheel
scrolls the conversation and a plain drag over it selects text and copies
it to the clipboard, both at the same time and without any key first (see
"Mouse" below).

`OSTACK_AGENT_TUI=inline` opens the inline chat instead (R5-6): the chat
does not switch to the terminal's alternate screen and never captures the
mouse. The banner
and every finished part of the conversation are printed once into the
terminal's own scrollback, so the mouse wheel, the scroll bar and
Shift+PageUp scroll the conversation and a plain drag selects and copies
its text, both at the same time and without any key first. Only the live
part under it is redrawn: the lines of the running turn not printed yet
(its last lines when they do not fit on the screen), the progress line,
the input box, the slash menu and the status line. The lines of a turn are
printed once the turn has finished (until then they can still change).
Ctrl-T prints the output of the last tool block below the conversation
(closing it again prints nothing); `/clear` starts a new conversation
under the old one, which stays in the scrollback; notes such as `press
Ctrl-D again to exit` are printed too. On exit the input box is erased
and the conversation stays on the terminal. The scroll keys and the mouse
items below are for the full-screen mode only.

The screen has the conversation (your questions, shown after a `> `
prompt, the answers while they stream, one collapsed block per tool call),
the input box (a `> ` prompt between two grey lines, one line, more with
Alt+Enter) and under it a grey status line
(`platform: ... | cloud: ... | provider: openai-compat | model: ...`, the
active model, never the `base_url` or the key). As in Claude Code, the
input box follows the conversation: right under the banner at the start,
moving down as the conversation grows, and at the bottom of the screen
once the conversation fills it (the conversation then scrolls above it). The banner at the top has the `credential:` line (see
**Credential line** above). The same preflight runs
before the screen opens; a setup error prints the same fixed message as the
line-based chat and exits 1 without opening the screen. Preflight warnings
are printed on stderr before the screen opens (visible again when it
closes).

- Enter sends the line (a question or a command).
- Input: Enter sends the whole input; Alt+Enter adds a line break (the
  input grows up to 6 lines, a multi-line question is sent as one
  question). Up/Down move between the lines of the input and, on its
  first/last line, walk the questions and commands sent in this session
  (newest first; Down ends on what you were typing). The input history is
  kept in memory only (never written to a file, at most 200 entries,
  blank and repeated inputs skipped) and `/clear` keeps it. Typing `/`
  opens the slash menu under the input box: one row per command that
  matches what you typed (`/` lists all of them, `/e` shows `/export` and
  `/exit`), each with a short description, the selected row marked `> `
  and highlighted (the first one at the start). Up/Down move the selection
  (wrapping around) while the menu is open; Tab puts the selected command
  in the input; Enter runs the selected command when it is the only match
  or was chosen with Up/Down (`/he` + Enter runs `/help`), otherwise it
  only puts it in the input (`/e` + Enter gives `/export`, a second Enter
  runs it); Esc closes the menu and clears the input (a running turn is
  cancelled as usual). Up/Down on a recalled history entry keep walking the
  history, also when the entry is a slash command. With no match the
  menu reads `no matching command; /help lists commands`. The menu goes
  away as soon as the input has a space, is empty again, is sent, or is a
  plain question (`/copy notes.md` and `/export FILE.md` are typed with
  their argument and sent as typed). An empty input shows a grey example
  question that is never sent.
- Esc or Ctrl-C cancels the running turn (the conversation stays as before
  the question); the turn ends with one note, `cancelled - back to the
  input` (the same for both providers), and the next question can be sent
  right away. With no turn running Esc does nothing (the input is kept) and
  Ctrl-C leaves with exit code 130.
- Ctrl-D on an empty input does not leave at once: it adds the note
  `press Ctrl-D again to exit`, and a second Ctrl-D right after it (the
  input still empty) leaves with exit code 0 (a running turn is cancelled
  first). Any other key in between (typing, Enter, Esc, ...) cancels the
  request, so the next Ctrl-D asks again. On a non-empty input Ctrl-D
  deletes the character under the cursor. `/exit` and `/quit` leave at
  once. The line-based chat keeps Ctrl-D (end of input) as a direct exit.
- Each finished tool call is one compact line: the redacted command, the
  duration and the exit status with the output line count, e.g.
  `> ostack cp-health  2.1s  exit 0, 12 lines` (`claude-code`:
  `exit ok` / `exit error`). A running tool shows the command alone. A
  failed tool (non-zero exit code, or a `claude-code` error) and a tool
  call refused by the read-only checks (`ostack tool: refused ...`,
  `openai-compat` only) each have their own style (red / yellow; bold and
  bold underline with `NO_COLOR`). A successful `ostack os <resource> show`
  also shows the resource status from its `status:` line before the
  duration, e.g. `> ostack os server show web-01  ACTIVE  0.8s  exit 0,
  30 lines` (only a single plain token of at most 32 characters; nothing
  for `list`, `--json` or a failed call). A long command is shortened so
  the resource status, duration and exit status stay visible.
- Answers are shown with simple markdown block styling (the full-screen
  chat only): `#` headings in bold without the `#` markers, bullets
  (`-`, `*`, `+`) as `- ` with their indentation, code blocks (between
  ```` ``` ```` or `~~~` fences) in their own style with the text exactly as
  written, `>` quotes shown as `| text`, and horizontal rules (`---`,
  `* * *`, `___`) as a line of `-`. A line that contains the redaction
  marker `***` is never shown as a rule (`* ***` stays a bullet
  `- ***`). The styling also applies while the answer streams
  (complete lines only) and happens after redaction; `/export`, the
  transcript, `ask`, `eval` and the line-based chat keep the raw markdown.
  Markdown tables (a header row followed by a delimiter row such as
  `|---|:---:|`) are shown with aligned columns, the header in bold:
  `| Name   | Status |`. Command output that merely contains `|` (no
  delimiter row) is never treated as a table, nor is anything inside a
  code block. A table with more than 20 columns or wider than a display
  line is shown with trimmed cells but no padding (a row that would still
  be wider than a display line is shown as written); extra cells of a row
  are kept after the aligned ones. Only spaces, `|` and `-` are added and
  a table row is never cut shorter than the same line outside a table, so
  a redacted `***` cell always stays visible. Inline markup (`**bold**`,
  `` `code` ``, links) is not rendered yet (planned next).
- Ctrl-T opens or closes the last tool block (its redacted output, at most
  200 lines, below the compact line).
- Scrolling the conversation (full-screen mode only; the inline chat
  leaves scrolling to the terminal): PageUp/PageDown move one page (the height of
  the chat pane; 10 lines before the first draw), Shift+Up/Shift+Down one
  line, Home goes to the top of the conversation and End back to the
  bottom. Home and End scroll only when the input is empty; while you are
  typing they move the cursor of the input as before. Up/Down without
  Shift stay the input history. The chat follows new lines only while it
  is at the bottom: once scrolled up, the streaming answer and new tool
  blocks never move what you are reading, and when new lines arrive below
  the pane shows one line `v new messages - End to jump` (bold, yellow;
  bold only with `NO_COLOR`; cut to the terminal width). End, or scrolling
  down to the last line, follows again and removes it. Sending a question
  or command (Enter on a non-empty input) also jumps back to the bottom,
  and `/clear` resets the scroll.
- Mouse (full-screen mode only, both providers, R5-7, like Claude Code):
  the mouse is always captured. The wheel over the conversation scrolls
  it by 3 lines per notch (the same scroll as the keys: scrolling down to
  the last line follows again), and a click on the `v new messages - End
  to jump` line jumps back to the bottom. A plain drag over the
  conversation (no Shift, no key first) selects text, shown reversed;
  when the button is released the selected text (trailing spaces of each
  line removed) is copied to the clipboard with the same OSC 52 sequence
  as `/copy`, and the status bar starts with `copied N characters` for 3
  seconds (`selection too large to copy, use /copy FILE.md` above 64 KiB).
  The selection stays while you scroll or type and goes away with the next
  click, `/clear` or a collapsed tool block. A click in the input moves its cursor, and the wheel over the
  input never changes its text. Dragging never cancels a running turn.
  The clipboard copy needs a terminal with OSC 52 (Windows Terminal,
  iTerm2, kitty, WezTerm, Alacritty, xterm with `allowWindowOps`; inside
  tmux `set -g set-clipboard on`); where it is missing, Shift+drag (Option
  or Alt in some terminals) still selects with the terminal itself, or use
  `/copy FILE.md`, or `OSTACK_AGENT_TUI=inline`.
- While a turn runs, the last line of the conversation shows its progress:
  an ASCII spinner, the elapsed time (`12s`, `1m05s`) and what the agent
  does (`thinking...`, `reading skill <name>`, `reading reference <path>`,
  `running: <command>` with the same redacted command as the tool block,
  `writing the answer...`). It moves even when nothing else changes and
  disappears when the turn ends. The answer still appears line by line
  (complete lines only, so redaction never sees half a secret). The
  line-based chat, `ask`, `eval`, `/export` and the transcript never show
  it.
- After a turn finishes, the status bar also shows how long the last turn
  took and the tokens it used, e.g.
  `platform: rhosp | cloud: lab | provider: openai-compat | model: m  |  last: 12.3s | tokens: 1234 in / 567 out`.
  The token part appears only when the provider reported usage (an
  endpoint that sends no usage shows the duration alone). A turn that ends
  with an error is still counted; a turn that was cancelled, raised or was
  refused keeps the values of the last finished turn; `/clear` removes them. Only formatted numbers are added (never text from the model or a
  tool); the launch banner, the line-based chat, `ask`, `eval`, `/export`
  and the transcript do not show them.
- `/help`, `/clear`, `/export [FILE.md]`, `/model [NAME]`, `/exit` (or
  `/quit`) work as in the line-based chat below; their messages are shown
  as notes. `/model NAME` switches to a listed model for the next turn
  (the conversation is kept, the status bar and the `/export` header
  follow it); it is refused while a turn runs, and a switch is dropped
  (with the same busy note) when a turn starts while it is prepared.
- `/copy [FILE.md]` (full-screen chat only, both providers; `/help` lists
  it on one extra line) copies the last finished answer: the same redacted
  lines that are shown (raw markdown, no styling), never a tool block or
  the whole conversation, never a partial answer while a turn runs (then
  `nothing to copy`; the turn goes on). `/copy` alone sends it to the
  terminal as an OSC 52 clipboard sequence (`ESC ] 52 ; c ; <base64> BEL`,
  at most 64 KiB of UTF-8, else `use /copy FILE.md`) and shows
  `copied the last answer via OSC 52; if your terminal does not support it,
  use /copy FILE.md`. Whether the terminal supports OSC 52 cannot be
  detected, so it is always sent: many terminals (kitty, WezTerm, iTerm2
  with clipboard access allowed, Windows Terminal, foot, Alacritty) copy
  it, others ignore it silently. Inside tmux it may need
  `set -g set-clipboard on` (tmux then forwards it to the outer terminal);
  GNU screen and some nested setups drop it: no passthrough wrapper is
  added. `/copy FILE.md` writes the
  answer to a new file instead, with the rules of `/export` (`.md` only,
  `~/` expanded, never overwritten, no symlink followed, mode `0600`); the
  note never shows the path. The line-based chat has no `/copy` (use the
  terminal's own selection or `/export`).

**Line-based chat (fallback).** Without a terminal (a pipe, a redirect, a
script) the chat is line-based and its output is unchanged. On a terminal
without the extra it is line-based too, after one line on stderr:

```
ostack-agent: full-screen chat needs the optional extra: pip install 'ostack-agent[tui]'
```

```
$ ostack-agent
ostack-agent 0.1.0
platform: rhosp | cloud: overcloud | provider: openai-compat | model: example-model
credential: reader
/help for commands, /exit to leave
provider: openai-compat, model: example-model
> is the control plane healthy?
> load_skill check-control-plane
  exit_code 0, 120 lines
> ostack cp-health
  exit_code 0, 14 lines
The control plane is healthy: ...
> and the computes?
...
```

- The `> ` prompt, the tool lines and all messages go to stderr; stdout
  holds only the answers (cleaned and redacted, once per turn).
- Spinner: while a turn runs, the line-based chat of both providers shows
  one line `| 12s  working` (ASCII frame, elapsed time, a fixed word; never
  model or tool text) on stderr only, never on stdout. It is erased before
  every other line and after the turn (with `\r` and spaces, no ANSI
  escapes), it is never shown at the `> ` prompt, and it is never wider
  than the terminal. It appears only when stderr is a terminal and `TERM`
  is not `dumb`: with stderr redirected or piped not one extra byte is
  written. `ostack-agent ask`, `eval`, `/export` and the full-screen chat
  have no such spinner.
- Commands (the whole line, surrounding spaces ignored): `/help` lists
  them, `/clear` starts a new conversation, `/export [FILE.md]` saves it
  (below), `/model [NAME]` shows or switches the model (below), `/exit` or
  `/quit` (or Ctrl-D)
  leaves with exit code 0. Any other line starting with `/` is
  `unknown command` (not echoed, nothing is sent). Every other non-empty
  line is sent as a question; empty lines are ignored and a question over
  8000 characters is refused (not echoed) and the session goes on.
- Context limit: when the conversation would exceed 400 messages or
  1,000,000 characters, the question is refused with
  `conversation too long; use /clear`. Nothing is trimmed silently.
- A turn that stops (`max_steps`, `timeout`, `error`) prints
  `ostack-agent: turn stopped (...)` and the session goes on. Ctrl-C during
  a turn drops that turn (the conversation stays as before the question)
  and prints `ostack-agent: interrupted`; Ctrl-C at the prompt leaves with
  exit code 130. Setup errors and output that cannot be written exit 1.
- `/export [FILE.md]` writes the current conversation (what the next turn
  would see) to a new markdown file. Without a name the file is
  `ostack-agent-YYYYMMDDTHHMMSSZ.md` (UTC time) in the current directory;
  a name is relative to the current directory, must end with `.md`, is at
  most 4096 characters without control characters and is never echoed.
  Only a leading `~/` is expanded (no environment variables, no globbing).
  The file is created with mode 0600 and is never overwritten: an existing
  file, directory or symlink, a missing directory or a write error prints a
  fixed message (such as `export: file exists, choose another name`) and
  the session goes on; you are not asked. `O_NOFOLLOW` covers only the last
  path component: a symlinked parent directory is followed. The content is
  redacted like all output (tool output, answers; the provider key and
  `base_url` are replaced with `***`), the system prompt is not exported
  and the header holds only provider, model, export time and platform.
  Before the first turn or after `/clear` it prints `nothing to export`.
  On success one line `ostack-agent: transcript exported (N messages)` goes
  to stderr. `/export` sends nothing to the provider and runs no tool.
- `/model` prints `model: <active model>` and `available: <names>`
  (`agent.model` first, then `agent.models`, comma separated) on stderr.
  The list is fixed when the chat starts: switching changes only the
  active model, and `/model` with the name of `agent.model` switches back.
  `/model NAME` with a NAME exactly from that list prints
  `ostack-agent: model set to NAME`; from the next turn on the same
  `base_url` and the same key (`api_key_env`) are used with that model, the
  conversation is kept, and the `/export` header shows the active model.
  Any other NAME prints `ostack-agent: unknown model (type /model to list)`
  (not echoed), nothing is sent and the model stays. Without
  `agent.models` only `agent.model` is available. The key and `base_url`
  are never shown.
- Otherwise the conversation is kept in memory only: nothing is written to
  disk and it is gone when the chat ends. There is no history file (and no
  line editing in the line-based chat).

**Data leaves the host** here too: every question, the earlier turns of the
conversation, the (redacted) tool output and the loaded skill files are
sent to `base_url` on every turn.

Without an `agent:` section, and when `config.yaml` is invalid,
`ostack-agent` and `ostack-agent chat` are exactly `ostack chat` (for
`provider: claude-code` see
[`ostack-agent chat` with `claude-code`](#ostack-agent-chat-with-claude-code)).

### `ostack-agent eval` (scoring the agent on recorded scenarios)

`ostack-agent eval [NAME ...] [--dir DIR] [--json] [--report]
[--allow-user NAME]` checks how well the configured model answers an
incident, without a cloud. A scenario is one operator question plus the
recorded output of the `ostack` commands an agent may run to answer it
(`<DIR>/<NAME>/scenario.json`; format in `src/ostack_agent/agent/evaluate.py`).
The agent runs one normal turn (same system prompt, skills and limits as
`ask`), but every `ostack` tool call is answered from the recordings: no
`ostack` command, ssh, `oc` or OpenStack API call ever runs. A command that
was not recorded gets a fixed "no recorded output" answer.

```
$ cd ostack-agent                       # a repo checkout: the scenarios are in tests/
$ ostack-agent eval
provider: openai-compat, model: example-model
PASS no-valid-host | steps 6 | tool calls 9 | evidence real 7 fake 0 | stop done
eval: 1/1 passed
```

- Only `agent: provider: openai-compat`. Without an `agent:` section, or
  with `provider: claude-code` (its tools are run by the Claude CLI and
  cannot be replayed), it prints one line and exits 1; it never falls
  back to `ostack ask`. The setup (preflight, provider, skills) is the
  same as `ask`.
- `--dir` defaults to `tests/fixtures/eval`, relative to the current
  directory (a repo checkout; a deployed copy has no `tests/`). Without a
  NAME every subdirectory whose name matches `[a-z0-9][a-z0-9-]{0,63}`
  runs, in alphabetical order, at most 32. A NAME must match that pattern
  (`../x`, `a/b`, `-x` are usage errors, exit 2, not echoed); the
  `name` inside `scenario.json` must equal its directory name.
- Reading is bounded: the scenario directory and `scenario.json` must not
  be symlinks, the file must be a regular file of at most 4 MiB of strict
  UTF-8 and a valid scenario. Otherwise the scenario counts as failed with
  one fixed reason (`stop not_run`); the path and the file content are
  never printed.
- Output (stdout): per scenario one line
  `PASS|FAIL <name> | steps N | tool calls N | evidence real R fake F | stop <reason>`,
  then `  - <reason>` per failure reason, and a last line
  `eval: P/T passed`. `--report` also prints each (redacted) report.
  `--json` prints one object `{"results": [...], "passed": P, "total": T}`;
  each result has `name`, `passed`, `stop_reason`, `steps`, `tool_calls`,
  `usage` (`input_tokens`, `output_tokens`), `missing_headings`,
  `root_cause_ok`, `evidence_real`, `evidence_fake`, `reasons` and
  `report`. The header and a `turn stopped (...)` line go to stderr.
- PASS means: the turn ended normally (`stop done`), the report has all 8
  headings of the RCA report template, its `Root cause` section contains
  every expected root cause phrase and does not say "not proven", and at
  least the expected number of distinct `Evidence` quotes
  (`-> "..."`, 12 characters or more) appear in one line of an output that
  was really replayed during the run, with no fake quote. Each failure
  reason is a fixed sentence, for example `report: an Evidence quote is not
  part of one line of the replayed output`.
- Exit codes: 0 when every scenario passed; 1 when one failed or could not
  be read, for config or setup errors (only the variable name of a missing
  key is shown) and when output cannot be written; 2 for an invalid NAME or
  more than 32 scenarios; 130 on Ctrl-C.
- The key and the full `base_url` are never printed (replaced with `***`,
  also inside the report and the JSON).

**Data sent to the provider:** only the scenario content (the question
and the recorded outputs the model asks for, redacted again) and the
skill files the model loads; nothing from your cloud. The scenarios in this
repository are scrubbed fixtures.

### `ostack-agent login` / `ostack-agent logout` (provider login)

`ostack-agent login` signs this user in to the Claude provider;
`ostack-agent logout` signs it out.

**Login with the Claude CLI (default on a terminal).** Run `ostack-agent
login` as the agent user with stdin and stderr on a terminal. It prints one
line, `ostack-agent: starting 'claude auth login': open the URL it shows in
a browser, log in, then paste the code where it asks`, and hands the
terminal to the Claude CLI's own sign-in, `claude auth login`: the same
`claude` as the chat preflight (`~/.local/bin/claude` below the passwd
home first, else `claude` on `PATH`), argv exactly `[<absolute claude
path>, "auth", "login"]`, no shell, `cwd /`, the OpenStack secret variables
(`OS_PASSWORD`, ...) and `CLAUDE_CODE_OAUTH_TOKEN` removed from its
environment. Follow what `claude` shows: open its URL, log in, paste the
code at its prompt. The Claude CLI stores its own login
(`~/.claude/.credentials.json` of this user, renewed by the CLI);
`ostack-agent` never reads what `claude` prints and never sees the code or
a token. Afterwards `ostack-agent` asks `claude auth status` (its JSON
`loggedIn`, nothing else is kept) and prints `ostack-agent: login saved
(Claude CLI login)`. A token stored earlier with `login --manual` is then
removed (one line says so), because a stored token would take precedence
over the CLI login. When `claude auth login` exits non-zero, the CLI is not
logged in afterwards, `claude auth login` runs longer than 15 minutes (it is stopped) or `claude` cannot be
found, `login` prints one fixed line that names `ostack-agent login
--manual` and exits 1, and nothing is changed; Ctrl-C prints
`ostack-agent: login: cancelled` (exit 1).

**Paste flow (`--manual`, and without a terminal).** Run `claude
setup-token` as the same user, then `ostack-agent login --manual` and paste
the token: on a terminal it is read without echo (after one hint line on
stderr), otherwise one line is read from stdin (at most 4096 bytes).
Without `--manual`, a stdin that is not a terminal (a pipe, a script) is
read the same way, so `echo "$TOKEN" | ostack-agent login` keeps working;
when stdin is a terminal but stderr is not, the hidden paste prompt is used.
The token is kept in `~/.config/ostack-agent/provider-token` and passed to
`claude` as `CLAUDE_CODE_OAUTH_TOKEN` (below).

**Logout.** `ostack-agent logout` removes the stored token and, when the
Claude CLI login file exists, runs `claude auth logout` (no input, output
discarded). It prints `ostack-agent: logged out`, or `ostack-agent: not
logged in` when there was nothing to remove (no process is started then);
a failing `claude auth logout` exits 1 with one fixed line.

On success the paste flow prints `ostack-agent: login saved`. Errors print
one fixed line on stderr and exit 1. A token is never printed, and neither
command reads `config.yaml`, so they work before the config exists; the
paste flow starts no process, the terminal login starts only `claude auth
login` and `claude auth status`, `logout` only `claude auth logout`. Inside
an agent session both refuse to start (exit 1). Apart from `login
--manual`, neither takes an argument: `ostack-agent login <anything>`
exits 2 with one fixed line and never echoes the argument (paste the token
at the prompt or on stdin instead). On a terminal where echo cannot be
turned off, `login --manual` fails with `ostack-agent: login: cannot read
the token` instead of reading the token with echo. `--manual` is the only
option `login` accepts, at most once, and any other argument next to it is
refused the same way.

**Whose login this is.** The login belongs to the Claude account of the
operator who logs in (`claude auth login`, or `claude setup-token` for
`--manual`); every `claude-code` session started
by this OS user (`ostack-agent`) runs on that account. The login is
stored per OS user, only for the `ostack-agent` user: by the Claude CLI in
`~/.claude/.credentials.json`, or (`--manual`) in
`~/.config/ostack-agent/provider-token` with mode `600`. Where your data
goes is always visible: the provider and the model are shown in the start
banner, in the status bar of the full-screen chat and by `ostack-agent
status`. When several operators share the `ostack-agent` user, they all use
the account of that one login: shared use needs a plan or account whose
terms allow it (for example a team or organization account), not a
personal subscription.

The stored token is used automatically by `ostack-agent ask` and
`ostack-agent chat` (line-based and full-screen) with `agent: provider:
claude-code`: it is passed to the `claude` process only through its
environment as `CLAUDE_CODE_OAUTH_TOKEN` (never in argv; the environment of
`ostack-agent` itself is not changed), replacing a
`CLAUDE_CODE_OAUTH_TOKEN` already set in your environment. Without a stored
token the environment of `claude` is unchanged. A stored token that cannot
be read safely (for example a file with group or other permission bits)
stops the run with `ostack-agent: the stored provider token cannot be
used; ...` (exit 1) and `claude` is not started. If the token ever shows up
in a line, the status bar or an `/export` file it is replaced by `***`.
The `openai-compat` provider, `ostack-agent eval` and the older `ostack
chat` / `ostack ask` launchers never read the token file. Tools that
`claude` runs (`ostack`) inherit its environment; the only shell command
of the runtime profile is `ostack`, which never prints environment
variables, and `Read`/`Grep` are limited to the deploy root.

- The file is always `~/.config/ostack-agent/provider-token`, where `~` is
  the home directory of the user in the passwd database (`HOME` and
  `XDG_CONFIG_HOME` are ignored).
- A token must be 20 to 1024 characters of `A-Z a-z 0-9 . _ ~ + / = -`
  (leading and trailing whitespace of the pasted line is dropped);
  otherwise nothing is written.
- `~/.config` and `~/.config/ostack-agent` are created with mode `0700`
  when missing. An existing `~/.config/ostack-agent` that is a symlink,
  not a directory, owned by another user or writable by group or others is
  refused. The file is written atomically (temporary file, `fsync`,
  rename) with mode `0600`; an existing `provider-token` symlink is
  refused and left unchanged.
- `logout` removes only the file (a `provider-token` symlink is unlinked,
  its target is not touched).

**Provider messages.** When the login is invalid, a usage limit is reached
or the provider API fails, the Claude CLI writes its own message (for
example one telling you to run a Claude command that does not exist in
`ostack-agent`) instead of an answer. With `agent: provider: claude-code`
that text is never shown, in `ostack-agent ask` (stdout, stderr and
`--json`), in both chats or in `/export`: the turn stops (exit 1 for
`ask`) with `ostack-agent: turn stopped (error): ` followed by one of
these fixed messages:

| Message | Meaning |
|---|---|
| `ostack-agent: provider login is missing or no longer valid; run 'ostack-agent login' (check with 'ostack-agent status')` | the provider refused the login: no token, or the stored token expired or was revoked; run `ostack-agent login` again (or `claude setup-token` and `ostack-agent login --manual`) |
| `ostack-agent: provider usage limit reached; try again later or contact the account owner` | the usage, rate or credit limit of the Claude account was reached (the reset time is not shown) |
| `ostack-agent: the provider returned an error; try again later` | any other message of the CLI itself (for example an API error) |

A message is recognized by the `"<synthetic>"` model of the CLI or by its
`error` field; an answer of the model that merely mentions a login or a
limit is shown as usual. A timeout or a cancel keeps its own message. The
older `ostack chat` / `ostack ask` launchers hand the terminal to `claude`
directly and are not affected.

### `ostack-agent status`

`ostack-agent status` shows which provider and model the agent uses and
whether a provider token is stored, so you can see what runs before you
start a session:

```
$ ostack-agent status
provider: claude-code
model: chosen by the Claude CLI
login: logged in
```

```
$ ostack-agent status
provider: openai-compat
model: example-model
api_key_env: OSTACK_LLM_API_KEY (set)
login: not logged in (run 'ostack-agent login')
```

- `provider:` is `claude-code` or `openai-compat` from `agent.provider`, or
  `- (no agent section in config.yaml)` (then `ostack-agent` runs the
  `ostack chat` / `ostack ask` launcher).
- `model:` is `agent.model`; with `claude-code` and no `agent.model` the
  Claude CLI chooses it (`model: chosen by the Claude CLI`).
- `api_key_env:` (`openai-compat` only) is the name of the variable and
  whether it is set and not empty; its value is never printed. `base_url`
  is not printed either (it is treated as a secret everywhere in the
  output of `ostack-agent`).
- `login:` is `logged in` (a token of `login --manual` is stored),
  `logged in (Claude CLI login)` (no stored token, and
  `~/.claude/.credentials.json` of the Claude CLI is a regular file; only
  `lstat`, never read), `not logged in (run 'ostack-agent login')` or
  `stored token unusable (run 'ostack-agent logout' and 'ostack-agent
  login')`. It is shown for every provider, although only `claude-code`
  uses it. `status` only looks at local files; it does not ask `claude`
  whether the login still works.
- An invalid or unreadable `config.yaml` is one fixed line `config: not
  usable (...)` (the error itself is shown by `ostack detect`); the login
  line still follows.

Every line is fixed ASCII text, redacted and at most 200 characters. The
token, the key, file paths and the home directory are never printed.
`status` writes no file and starts no process. Exit code 0, or 1 when
`config.yaml` or the stored token cannot be used; `status` takes no
arguments (`ostack-agent status <anything>` exits 2 with one fixed line and
never echoes the argument).

### `ostack-agent doctor`

`ostack-agent doctor` checks the installation of the agent user (and, on
RHOSP, its ssh path to the nodes) and prints one line per check (`PASS`, `WARN` or `FAIL`, the check name and a
fixed hint), then a summary line:

```
$ ostack-agent doctor
PASS  config  config.yaml is valid
PASS  clouds  clouds.yaml is private to this user and has the entry 'overcloud-reader'
PASS  cloud-auth  authenticated and read quotas with cloud 'overcloud-reader'
PASS  credential-expiry  reader credential expires in 87d 3h
PASS  credential-role  credential role: reader
PASS  profile  deploy root, skills and runtime profile match this version
PASS  nodes  all 3 node(s) answer the node wrapper (protocol 2)
PASS  provider-cli  provider CLI: installed (version 2.1.7)
PASS  isolation-overcloudrc  this user cannot open the overcloudrc of the stack user
PASS  isolation-sudo  this user has no password-less sudo
WARN  extras  optional extra missing: [osc] (ostack os); install with pip install 'ostack-agent[osc]'
PASS  locale  C.UTF-8 locale is available (needed by Ansible in the install scripts)
doctor: 11 pass, 1 warn, 0 fail
```

The checks, always in this order:

- `config`: `config.yaml` is valid. When it is not, the line is `FAIL` and
  the hint points to `ostack detect`, which shows the error itself.
- `clouds`: the agent's `~/.config/openstack/clouds.yaml` (below the passwd
  home, the file `runtime/create-reader-credential.sh` writes; only this
  path: `OS_CLIENT_CONFIG_FILE`, `./clouds.yaml` and `/etc/openstack` are
  not looked at) is a regular file (not a symlink) owned by the agent user
  with no group or other permission bit (`600` or `400`), at most 1 MiB,
  and its `clouds` mapping has the entry named by `cloud` in
  `config.yaml`. The file is opened read-only without following a final
  symlink and parsed with a safe YAML loader only. Each problem is a
  `FAIL` with a fixed hint (missing: an operator creates the reader
  credential, step 2 above; too open: `chmod 600`); an
  invalid `config.yaml` or no `cloud` in it is a `FAIL` without opening
  the file. An entry whose `auth_type` is not `v3applicationcredential` is
  a `WARN`. Only the cloud name from `config.yaml` is ever shown: never a
  value of the file (`auth_url`, project, user name or secret). This
  check itself attempts no authentication (see `cloud-auth`).
- `cloud-auth`: one light authentication with the reader credential: the
  `ostack` read tool of this installation (next to the running
  `ostack-agent`, in the same venv `bin`) is started as a child process
  with exactly `ostack info quota` (authentication plus the compute,
  network and volume quotas of the credential's own project). It runs
  with a 30 second limit and an environment of its own:
  `PATH=/usr/bin:/bin`, `LANG=C.UTF-8`, `HOME` (the passwd home, so the
  agent's `~/.config/ostack-agent/config.yaml` and
  `~/.config/openstack/clouds.yaml` are used) and `OSTACK_CONFIG` only
  when it is set to an absolute path for `doctor` (so the child loads the
  same config as the `config` check); no `OS_*` variable of the caller
  (such as `OS_CLOUD`, `OS_PASSWORD` or `OS_CLIENT_CONFIG_FILE`) reaches
  it. Exit 0 is `PASS` ("authenticated and read quotas with cloud
  '<cloud>'"); any other exit code is `FAIL` (wrong or expired credential,
  Keystone unreachable or a policy refusal: run `ostack info quota` as the
  agent user to see why), as are a timeout and a tool that cannot be
  started. A missing or non-executable `ostack` is a `FAIL` without a
  process. The output of the tool is never shown nor parsed: only its exit
  code counts. A quota read refused by the policy of one service (but not
  all three) still exits 0, so this check proves that the credential
  authenticates, not that every read is allowed. When `config.yaml` is
  invalid, sets no `cloud`, or the `clouds` check is `FAIL`, this check
  is a `WARN` ("not tried") and starts nothing. A `config.yaml` that
  `doctor` found only in its current directory is not seen by the child
  (it runs in `/`): use `OSTACK_CONFIG` or `~/.config/ostack-agent/`.
- `credential-expiry`: how long the reader credential stays valid. Only
  after `cloud-auth` is `PASS` (otherwise a `WARN` "not checked: cloud
  authentication did not pass" without a process), the same `ostack` tool
  runs as a child process with exactly `ostack info credential --json`,
  with the same environment and 30 second limit as `cloud-auth`. Only
  `expires_in_seconds` (and, when it is `null`, `expires_at` = `never` or
  `unknown`) is read from its output; the id, name and date are never
  shown, only the remaining time (`3d 4h`, `5h 10m`, `42m`, `30s`)
  computed by the tool with its own clock. At least 24 hours left is
  `PASS` ("reader credential expires in ..."); less is `WARN` (an
  operator rotates it soon, step 2 above); 0 or less is `FAIL` (expired:
  an operator rotates it). A credential that never expires is a `WARN`
  (create an expiring one, step 2). A non-zero exit (not an application
  credential, a policy refusal, or a credential created with the older
  `access-rules.example.yaml` without the `GET
  /v3/users/*/application_credentials/*` rule: rotate it), a timeout, a
  tool that cannot be started, an `unknown` expiry or any other output is
  a `WARN` with a fixed hint: authentication already works. A credential
  that has really expired usually makes `cloud-auth` fail first.
- `credential-role`: the role class of the reader credential, read from the
  output of the SAME `ostack info credential --json` child as
  `credential-expiry` (one process for both checks; skipped as a `WARN`
  without a process unless `cloud-auth` is `PASS`). Only `role` (exactly
  `admin`, `member`, `reader` or `unknown`) and `access_rules` (a count or
  `null`) are read. `reader` is `PASS` ("credential role: reader").
  `admin` is always a `WARN`: "credential role: admin (read-only enforced
  by ostack-agent)", without server-side access rules, or with access rules
  whose enforcement cannot be verified from the client (each service
  enforces them only when its `[keystone_authtoken] service_type` is set).
  `member` (may write through the API) and `unknown` are a `WARN` too: an
  operator creates a reader credential (step 2). A child that failed, timed
  out or printed anything else is a `WARN` "cannot tell the credential
  role". The read tool still refuses every write, whatever the role.
- `profile`: the deploy root (`deploy_root` from `config.yaml`, else
  `~/ostack-agent`) and its `.claude/skills` exist; the runtime profile
  `runtime/claude-settings.json` is a regular file (not a symlink) equal to
  the one of this version; there is no `.claude/settings.local.json` and no
  `.claude/settings.json` other than an exact copy of the profile. These
  are the same checks as before `ostack chat` / `ostack ask` and the
  `claude-code` provider start.
- `nodes`: with `platform: rhosp`, every node of `config.yaml` (in config
  order, one after the other) answers the node wrapper request `version`
  over ssh with exactly `ostack-node-wrapper 2`. The ssh command is the
  one `ostack logs` / `ostack node` use (same options, `ssh_user`,
  `known_hosts`, 60 second limit per node, `ConnectTimeout=10`) and
  `version` is the only request sent; a slow cloud can take up to about
  N x 60 seconds. `FAIL` when a node does not answer (ssh error, timeout,
  wrapper refusal) or answers anything else: the hint gives the count and
  at most five node names from `config.yaml` and suggests rerunning
  `node-wrapper/install.yml` or `runtime/write-agent-ssh-trust.sh`; it
  never shows an address, the ssh error or the wrapper output. An invalid
  `config.yaml` is a `FAIL` without ssh; no nodes in `config.yaml`, or a
  platform other than `rhosp` (`auto`, `rhoso`, `kolla`), is a `WARN`
  without ssh ("not checked for this platform").
- `provider-cli`: with the `claude-code` provider (the default, also when
  `config.yaml` is invalid) the Claude CLI installed for the agent user at
  `~/.local/bin/claude` (below the passwd home, the path `ostack chat`
  uses) exists, is a regular executable file and answers `claude
  --version` with a version number (`major.minor.patch`); only that
  validated number is shown. Missing CLI: `FAIL` (run
  `runtime/setup-runtime-user.sh`); not executable, a dangling symlink,
  a failing or timed-out `--version` or output that is not a version:
  `FAIL` with a fixed hint (the output is never shown). Then the login
  state, in this order. First the token stored by `ostack-agent login --manual`
  (`~/.config/ostack-agent/provider-token`, read and validated exactly as
  `ostack-agent status` and chat/ask do; the token is never shown): a
  stored token is `PASS` ("logged in with a token of 'ostack-agent login --manual'", the
  Claude login file is then not looked at); an unusable token file is
  `FAIL` (run `ostack-agent logout` and `ostack-agent login`), whatever the
  Claude login file says, because chat and ask refuse to start with it and
  never fall back to another login. Without a stored token,
  `~/.claude/.credentials.json` must exist as a regular file. It is only
  looked up (`lstat`), never opened or read. When it is missing the line
  is `WARN` ("not logged in": run `ostack-agent login` as the agent user,
  which runs `claude auth login`); a symlink or anything other than a
  regular file is also `WARN`. A `WARN` here does not change the exit
  code. So `ostack-agent status` "logged in" and this `PASS` agree, as do
  "stored token unusable" and this `FAIL`. With the `openai-compat`
  provider no CLI is used and the token is not looked at: `PASS` without
  starting a process (its token state is shown by `ostack-agent status`).
- `isolation-overcloudrc`: the agent user cannot open
  `/home/stack/overcloudrc` (the director admin credentials). The file is
  only opened (read-only, no symlink followed, non-blocking) and closed at
  once; not one byte is read. `FAIL` when it opens; "permission denied",
  "not found", "not a directory" and "symlink" are `PASS`.
- `isolation-sudo`: runs `/usr/bin/sudo -n true` (non-interactive, never
  asks for a password). Exit 0 means the agent user has password-less
  sudo: `FAIL`. Any other exit code, or no `/usr/bin/sudo` at all, is
  `PASS`; a timeout or another error is `FAIL` ("cannot tell"). The output
  of `sudo` is never shown. Note that a refused `sudo` may be logged (and
  mailed to root) by sudo itself as a denied attempt.
- `extras`: the optional extras `[tui]` (full-screen chat) and `[osc]`
  (`ostack os`) are installed. A missing extra is a `WARN`, never a
  `FAIL`.
- `locale`: the `C.UTF-8` locale that the install scripts give Ansible
  is available: `/usr/bin/locale charmap` runs with the minimal child
  environment plus `LC_ALL=C.UTF-8` (10 second limit) and must exit 0
  and print exactly `UTF-8`. Anything else (another charmap such as
  `ANSI_X3.4-1968`, no output, a non-zero exit) is a `WARN` with the hint
  `the C.UTF-8 locale is not available; the install scripts need it for
  Ansible: install glibc-minimal-langpack or glibc-langpack-en`; a missing
  `/usr/bin/locale`, a timeout or another start error is a `WARN` ("cannot
  tell"). Never a `FAIL`: the agent itself does not need Ansible. The
  output of `locale` is never shown, and `doctor` does not change its own
  locale.

`ostack-agent doctor --json` prints the same as one JSON object:
`{"checks": [{"name": ..., "state": ..., "hint": ...}, ...], "summary":
{"pass": N, "warn": N, "fail": N}}`.

`doctor` is read-only: it writes no file and opens no network connection
itself. Network access happens only in child processes: the
`ssh ... version` of the `nodes` check (through the `ssh` client like
`ostack node`), the `ostack info quota` of the `cloud-auth` check and the
`ostack info credential --json` of the `credential-expiry` and
`credential-role` checks (one child for both; the
read tool connects to Keystone and the quota APIs of the cloud; `doctor`
imports no OpenStack library). Besides those it starts only three fixed
commands, `/usr/bin/sudo -n true`,
`<passwd home>/.local/bin/claude --version` and
`LC_ALL=C.UTF-8 /usr/bin/locale charmap`. These five commands run
without a shell or input, with error output discarded, a timeout (10
seconds, 30 for the two `ostack` commands) and stdout capped at 4 KiB, each
with a minimal environment of its own
(`PATH=/usr/bin:/bin`, `LANG=C.UTF-8`, plus `DISABLE_AUTOUPDATER=1` for
`sudo`, `claude` and `locale`, `HOME` for `claude` and `ostack`, an absolute
`OSTACK_CONFIG` for `ostack` and `LC_ALL=C.UTF-8` for `locale`): no other variable of the caller (such as
`OS_PASSWORD` or a provider key) reaches them. Its output is fixed
ASCII text, redacted the same way as `status`; it never prints a path
below a home directory, the content of a file or a secret. A check that
fails in an unexpected way is a `FAIL` line, never a traceback. Exit code
1 when any check is `FAIL`, else 0 (also with `WARN`). Any argument other
than `--json` (`ostack-agent doctor extra`, `--foo`) exits 2 with the fixed
line `ostack-agent doctor: invalid arguments (see 'ostack-agent doctor
--help')` and is never echoed. Inside an agent session it exits 1 before
reading `config.yaml`, like every `ostack-agent` command.

### `ostack-agent audit` (audit log)

`ostack-agent ask` and `chat` (both providers, line-based and full-screen)
append one JSON line per question and per tool call to the audit log of the
agent user, `~/.local/state/ostack-agent/audit.jsonl` (home from the passwd
database; directory `0700`, file `0600`). A `question` record holds the
time (UTC), a session id per process or chat, the operator (the login user,
also through `sudo`), `SUDO_USER`, the runtime user, the provider, the
model, the redacted question (at most 2000 characters) and `credential`:
the role class of the cloud credential (`admin`, `member`, `reader` or
`unknown`, from the one credential check of the chat that also makes the
banner `credential:` line) or `null` when there is no answer and always
for `ask` (which never runs that check). Never a raw role name or any
other credential detail. A `tool` record
holds the same identity fields, the redacted command (`argv`), its exit
code and its duration. Tool output is never logged. The question is
written before it is sent to the provider; when the log cannot be written
the turn stops (fail-closed). The file rotates at 5 MiB to `.1`, `.2` and
`.3` (3 copies; the oldest is dropped).

The log is an operator's record, not a tamper-proof log: the agent user
owns it and can change or remove it.

`ostack-agent audit` reads it back, oldest first:

```
$ ostack-agent audit --since 1h
2026-12-09T10:00:00.000Z | 0123456789abcdef | stack | question | claude-code/sonnet | credential=reader | why is vm-a in ERROR?
2026-12-09T10:00:01.250Z | 0123456789abcdef | stack | tool | exit=0 | 1250ms | ostack info server vm-a
```

- `--since <n>(s|m|h|d)` keeps the records of the last period (at most
  `30d`, like `ostack logs --since`).
- `--limit N` keeps the newest N records (1 to 1000, default 100); when
  more records are in range, a last line `<n> older records omitted (use
  --since/--limit)` says so. Lines that are not a valid record are never
  shown, only counted (`<m> malformed lines skipped`). Without records the
  output is `no audit records`.
- `--json` prints one document `{"records": [...], "omitted": n,
  "malformed": m}` with the record fields as written.
- A missing value is shown as `-` (`credential=-` also for records
  written before the `credential` field existed; they are still read, and
  `--json` gives them `"credential": null`). Every value is redacted again when it
  is read and every line is cleaned of terminal control characters, so the
  log content cannot move the cursor or start a new line.

`audit` is read-only: it creates, writes or locks no file (without a log
it prints `no audit records` and creates no directory), reads neither
`config.yaml` nor the token file and starts no process. A log directory or
file that is a symlink, belongs to another user or is open to group or
others is refused with one fixed line and exit code 1. Exit code 0
otherwise. An invalid `--since`, a `--limit` out of range or any other
argument exits 2 with the fixed line `ostack-agent audit: invalid arguments
(see 'ostack-agent audit --help')` and is never echoed. Inside an agent
session it exits 1 before reading the log, like every `ostack-agent`
command. There is no `ostack audit`: the tool CLI cannot read the log.

### `ostack-agent --version`

`ostack-agent --version` prints the package version and exits 0:

```
$ ostack-agent --version
ostack-agent 0.1.0
```

When the build or deploy step wrote the git-ignored package-data file
`src/ostack_agent/BUILD_COMMIT` (one lower-case hex git hash of 7 to 40
characters, at most one trailing newline), the commit is added; a full
40-character hash is shortened to its first 12 characters:

```
$ ostack-agent --version
ostack-agent 0.1.0 (commit 0123456789ab)
```

`runtime/setup-runtime-user.sh` writes `BUILD_COMMIT` into a new deploy copy
(first run and `--upgrade`), before pip installs it, with the commit read
from the `.git` directory of the checkout, without running `git` (root
only reads files there; no hooks, git config or `safe.directory` of the
checkout are involved). It uses a `.git` directory (not a symlink; the
`.git` file of a worktree or submodule is not used) whose `HEAD` holds a
40-character SHA-1 hash (detached) or `ref: refs/heads/<branch>`; the
branch hash comes from `.git/refs/heads/<branch>` or, when that file is
missing, from the exact `<hash> refs/heads/<branch>` line of
`.git/packed-refs`. Symlinks, oversized files, SHA-256 repositories and
any other ref leave the commit unknown, which is not an error: the script
prints `build commit: <first 12 hex>` or `build commit: unknown (no usable
git metadata); --version shows the package version only`. A
`BUILD_COMMIT` file in the checkout itself is never deployed, and an
existing deploy copy that a first run skips is not touched.

The commit appears only when `BUILD_COMMIT` exists in the installed
package; `--version` never runs `git` or any other process, uses no
network, reads no `config.yaml`, token or audit log and writes nothing. A
missing, invalid, oversized or symlinked `BUILD_COMMIT` is ignored without
a message and its content is never printed. It also works inside an agent
session. `ostack --version` is unchanged and never shows a commit. Changes
per version are listed in `CHANGELOG.md`.

## Skills

Skills live in `.claude/skills/<name>/SKILL.md` of the deploy copy and are
used by both providers (see
[Agent application (ostack-agent)](#agent-application-ostack-agent)):

- `claude-code` (and `ostack chat` / `ostack ask`): Claude Code, started in
  the deploy root, picks a skill by its `description` when a question
  matches, or the operator names it (for example `/check-control-plane`).
- `openai-compat`: the in-process agent reads a skill with `load_skill` and
  its extra files with `read_reference`, only from
  `<deploy_root>/.claude/skills`; the system prompt tells it which skill
  fits which kind of question.

The skills are provider-neutral: the same files serve both providers, and
they name only `ostack` commands, never a provider-specific tool.

| Skill | Use |
| --- | --- |
| `openstack-info` | information questions: servers, hypervisors, compute services, network agents, ports, volumes, quotas, server action history with request IDs, platform; other list/show reads (networks, routers, images, placement, load balancers, stacks, ...) through `ostack os` |
| `check-control-plane` | control plane health: runs `ostack cp-health`, explains the `OK` / `DEGRADED` / `UNKNOWN` verdict and the key lines, then read-only follow-up checks |
| `trace-request-id` | follows one `req-<uuid>` (given by the operator or taken from `ostack events server`) through the service logs with `ostack logs --req-id` and answers with a UTC timeline and the first failure point |
| `openstack-rca` | incident root cause analysis: `ostack detect`, then Symptoms, Timeline, Hypotheses, Evidence, Conclusion with only `ostack` commands; every claim quotes an `ostack` output line, unknowns are listed, and the answer follows `report-template.md`. Platform notes (node roles, log services, key pacemaker bundles, failure pattern table) in `references/rhosp.md` (RHOSP) and `references/rhoso.md` (RHOSO) |

Skills only ever call `ostack` commands (never `openstack`, ssh, `oc`, `pcs`,
`podman` or a shell pipeline) and refuse change requests: the operator
performs any change. When a command is refused or denied (permission,
policy, 403), the skills and the `openai-compat` system prompt never suggest
widening permissions (allowlist, settings, `/permissions`, sudoers, policy)
or admin credentials; they offer the matching `ostack` command or ask the
operator to run the command themselves and paste the output.
`tests/test_skills.py` enforces this: frontmatter
(`name` equals the directory, `description` says when to use it), at most 150
lines, every command in code blocks and inline code (also in extra files such
as `references/*.md`) validated against the real CLI (subcommands, `info`
resources, `logs` services, `node` checks, options), no real IP addresses
or secrets, the same permission rule in every `SKILL.md`, and no advice that
widens permissions in the skills, references or system prompt.

A worked example: [docs/scenarios/no-valid-host.md](docs/scenarios/no-valid-host.md)
walks `openstack-rca` end to end for an instance in ERROR with "No valid
host" (commands, expected output, filled RCA report). It runs from scrubbed
fixtures; `tests/test_scenario_no_valid_host.py` drives the same commands
through the CLI and checks the document against the real output.

## Node wrapper

`node-wrapper/ostack-node-wrapper.sh` is the SSH `ForceCommand` wrapper
installed on RHOSP nodes for a dedicated read-only user (`ostack-ro`). It
accepts only a fixed protocol (v2: `version`, `list-services`,
`tail <service> [N]`, `grep-req <service> <req-id>`, `check <uptime|df|free>`,
`cp pacemaker`, `cp containers`), validates every input character, maps
services to fixed log paths and never runs arbitrary commands. `tail` and
`grep-req` read the current log file and, only from the same fixed path with
the suffix `.1`, its plain rotation (`tail` only when the current file has
fewer than N lines); a node with an older wrapper must get the new script
(reinstall or run the playbook again). The two `cp`
checks are the only sudo use, each limited by its own sudoers rule to one
exact argv: `crm_mon --one-shot --inactive` and
`podman ps --all --format {{.Names}}|{{.Status}}`. The user is deliberately not
in `haclient` (without Pacemaker ACLs that group can write the cluster
configuration). Installation (user, restricted SSH key, sshd `Match` block,
log ACLs, sudoers) and the full protocol are in
[node-wrapper/INSTALL.md](node-wrapper/INSTALL.md).

## Configuration

`ostack_agent.config.load_config()` reads the first file found in this order:
an explicit path, `$OSTACK_CONFIG`, `./config.yaml`,
`~/.config/ostack-agent/config.yaml`. A missing explicit path or
`$OSTACK_CONFIG` target is an error; with no file at all the defaults are used
(`platform: auto`, no nodes). See `config.example.yaml`:

```yaml
platform: rhosp          # auto | rhosp | rhoso | kolla (config wins over detection)
cloud: overcloud-reader  # cloud name in clouds.yaml (reader application credential)
region: regionOne        # optional
ssh_user: ostack-ro
log_timezone: UTC        # zone of log timestamps without an offset (default UTC)
nodes:                   # list every controller with roles: [controller]
  - name: overcloud-controller-0
    address: 192.0.2.10  # hostname, IPv4 or IPv6 only
    roles: [controller]
    # log_timezone: "+07:00"  # optional per-node override
  - name: overcloud-controller-1
    address: 192.0.2.11
    roles: [controller]
  - name: overcloud-controller-2
    address: 192.0.2.12
    roles: [controller]
  - name: overcloud-novacompute-0
    address: compute-0.example.com
    roles: [compute]
```

`log_timezone` (top level, optionally overridden per node) is `UTC`, a fixed
offset `+HH:MM` / `-HH:MM` (colon required, hours 00-23) or an IANA zone name
such as `Asia/Jakarta` (needs the system time zone database or the `tzdata`
package). Set it to the node clock zone (`timedatectl`) when the nodes do not
run in UTC; see [`ostack logs`](#ostack-logs). In zones with daylight saving
time, a repeated or skipped local hour is read with the offset in force
before the change.

The file must not contain secrets: any key that looks like a password,
secret, token, key or credential is rejected. Authentication goes through
`clouds.yaml` or environment variables. Unknown keys, duplicate node names and
names or addresses that could be read as ssh options (leading `-`, `user@`,
spaces, shell characters) are rejected. Error messages never echo config
values or secret-looking keys (file paths may appear).
Used by `ostack info server|hypervisor|service|agent|port|volume|flavor|quota`, `ostack events server` and `ostack os` (`cloud`; `ostack os` also `region` and `openstack_cli`), by `ostack detect` (`platform`) and by `ostack logs` (also `log_timezone`), `ostack node` and `ostack cp-health` (`platform`, `ssh_user`, `nodes`; RHOSO `cp-health` and `logs` only `platform`).

### `openstack_cli` and the `[osc]` extra

`ostack os` needs python-openstackclient. It is not a core dependency;
install it with the optional extra, into the same venv as `ostack`:

```
pip install 'ostack-agent[osc]'    # adds python-openstackclient + plugins
```

The extra also installs the plugins osc-placement, python-octaviaclient and
python-heatclient (placement, load balancer and Heat stack reads); pip picks
releases that support the Python of the venv (3.9 on RHEL 9).

By default (no `openstack_cli`) `ostack os` runs python-openstackclient
in-process behind the read-only HTTP guard; no `openstack` binary is used.
To run another installation as a child process instead, set the optional
top-level key (that path is NOT covered by the HTTP guard; only the argv
guard of `ostack os` applies, so prefer the default; it is refused when the
token of `cloud` has the `admin` role or its roles cannot be verified, and
`cloud` is read only from `$HOME/.config/openstack/clouds.yaml` or else
`/etc/openstack/clouds.yaml` (a regular file, not a symlink), see
[`ostack os`](#ostack-os)):

```yaml
openstack_cli: /opt/osc-venv/bin/openstack
```

`openstack_cli` must be an absolute path (no `~`, no relative path, no control
characters, at most 4096 characters). The file must be a regular file the
agent user can execute; when it is a symlink, the directory of its final
target must not be writable by group, other or the agent user. If the binary
is missing or fails a check, the tools report one fixed line without the path:
`openstack CLI not available: install the [osc] extra (pip install
'ostack-agent[osc]') or set openstack_cli in config.yaml`.

### `agent:` (LLM provider of `ostack-agent`)

Optional section for the agent application; the `ostack` tool CLI ignores it.
`openai-compat` is used by `ostack-agent ask` (see
[`ostack-agent ask` with `openai-compat`](#ostack-agent-ask-with-openai-compat);
`POST {base_url}/chat/completions`) and by `ostack-agent [chat]` (see
[`ostack-agent chat` with `openai-compat`](#ostack-agent-chat-with-openai-compat)).
`claude-code` is used by `ostack-agent ask` (see
[`ostack-agent ask` with `claude-code`](#ostack-agent-ask-with-claude-code):
one `claude -p --output-format stream-json` run with the question on stdin
and a total deadline of `timeout_s`) and by `ostack-agent [chat]` (see
[`ostack-agent chat` with `claude-code`](#ostack-agent-chat-with-claude-code):
one Claude session per chat, resumed with `--resume <id>` kept in memory
only, the deadline per turn):

```yaml
agent:
  provider: openai-compat              # openai-compat | claude-code
  base_url: https://llm.example.com/v1 # openai-compat only, required
  model: example-model                 # required for openai-compat, optional for claude-code
  models:                              # openai-compat only, optional: more names for /model
    - example-model-large
    - example-model-small
  api_key_env: OSTACK_LLM_API_KEY      # NAME of the env var holding the key, optional
  max_steps: 20                        # 1-50, default 20
  timeout_s: 600                       # seconds, >0 and <=1800, default 600
```

- `api_key_env` is the **name** of an environment variable, never the key:
  upper-case `A-Z0-9` with at least one `_`, at most 64 chars. It is the only
  key containing `key` that `config.yaml` accepts, and only at exactly
  `agent.api_key_env`. Names starting with `OS_` (OpenStack credentials),
  `LD_`, `PYTHON`, `SSH_` and `PATH`, `HOME`, `USER`, `SHELL`,
  `OSTACK_CONFIG` are refused, so no other variable is ever sent to the
  provider. Omit it for a local model without a key.
- `base_url` must use `https://`; `http://` is accepted only for a loopback
  host (`localhost`, `127.0.0.0/8`, `::1`). User info (`user:pass@`), a query
  and a fragment are refused because they could carry a key.
- `openai-compat` never follows redirects, always verifies TLS certificates,
  caps responses at 4 MiB and the socket timeout at `min(timeout_s, 300)`
  seconds, sends loopback `http://` requests without a proxy and never shows
  the key, the full `base_url` or the response body in an error.
- `claude-code` refuses `base_url`, `api_key_env` and `models`.
- `model`: 1-128 chars `[A-Za-z0-9._:/@-]`, not starting with `-`.
- `models`: optional list of 1-16 different model names (each like
  `model`) served by the same `base_url` with the same key; the
  chat (line-based and full-screen) can switch to them with `/model NAME`.
  The allowlist is
  `model` first, then `models` (a repeat of `model` is listed once); no
  other name can be chosen in the chat.

## Read-only guard

`ostack_agent.readonly` is the single enforcement point for the read-only
rule. It is default-deny and has no bypass switch:

- `check_openstack_argv(argv)` allows only the `openstack` (resource, action)
  pairs in the ordered table `readonly.OPENSTACK_COMMANDS`, actions `list` or
  `show` only (e.g. `server show`, `server event list`, `compute service
  list`, `resource provider usage show`; `quota`/`limits` show only, `stack`,
  `stack resource`, `stack event`, `endpoint` and `catalog` list only).
  Write verbs, `token issue`,
  credentials, consoles, `server password`, barbican secrets, `configuration
  show`, `stack show/environment/template/output`, `--private-key` and
  secret-bearing options such as `--os-password` are rejected. The command
  words must be the first tokens, with no option before or between them
  (`server show -f json ID` is allowed, `-f json server show ID` and
  `server -f json show ID` are not). Global options are always rejected, in
  any position and in any case, also as `--opt=value` or an abbreviation
  (down to one letter, e.g. `--i` or `--l`):
  every `--os-*` option (including `--os-cloud`; the cloud comes from the
  config), `--insecure`, `-v`/`-vv`/`--verbose`, `--debug`, `--log-file`,
  `--help`/`-h`, `--version` and `--timing`. A short option that is not a
  negative number and does not start with `-f`/`-c` (they take a value:
  `-fjson`, `-cHost`) is rejected when it contains `h`, `v` or `=` anywhere
  (`-nh`, `-qnh`, `-q=v`); `-q`, `-qq` and `--limit -1` pass.
  `image list --private` is rejected on purpose: `--private` is an
  abbreviation of `--private-key` (`image list` without it works).
- `check_oc_argv(argv)` allows only `get`, `describe`, `logs`, `api-resources`
  and `version` as the first token. `exec`, `rsh`, `debug`, `apply`, ... and
  any read of secrets (`get secret`, `secret/x`, `pods,secrets`, `--raw`, `-f`)
  are rejected.
- `check_http_method(method)` allows only `GET` and `HEAD`.
- `check_http_request(method, url, token_target)` is the HTTP guard of the
  in-process OpenStack API reads (`ostack info`, `ostack events`):
  `api.client.default_connection_factory` installs it on the keystoneauth1
  session before the first request, so every request of the connection
  (SDK calls, version discovery, the token request, re-authentication,
  retries and redirects) is checked with its final method and URL before it
  is sent. `GET` and `HEAD` pass; the only `POST` allowed is the Keystone
  token request to exactly `<auth_url>/v3/auth/tokens` (same scheme, host
  and port as the cloud's `auth_url`, no query, no percent escape); every
  other request is refused and never reaches the network. When the
  `auth_url` is missing or not a plain `http(s)` URL, or the guard cannot
  be installed, no connection is made. The `ostack os` subprocess is not
  covered by this guard yet (only by `check_openstack_argv`).

Denied option groups include: file-based output (`-o *-file`, `go-template`,
`--template`, `-f`), kubeconfig/context switching (`--kubeconfig`, `--context`,
`--cluster`, `--user`, `--server`, `--as`), auth-url/endpoint override
(`--os-auth-url`, `--os-endpoint`, `--os-url`), log-file/debug (`--log-file`,
`--debug`) and watch/follow (`-w`, `--watch`, `-f`, `--follow`). `oc -o` accepts only
`wide`, `name`, `json`, `yaml`, `jsonpath=...` and `custom-columns=...`.

Every violation raises `ReadOnlyViolation` with a short message that never
echoes argv values.

## Secret redaction

Every command must pass its output through `ostack_agent.redact` before
printing: `redact_text(text)` for free text (log lines, CLI output, INI/YAML)
and `redact_obj(obj)` for parsed JSON/YAML (returns a redacted copy).

- Values of sensitive keys become `***` while the key name stays visible:
  `password`, `*_password`, `adminPass`, `passphrase`, `secret`, `token`,
  `api_key`, `private_key`, `*_secret_key`, `*encryption_key`, `kek`,
  `tls.key`, fernet keys, ... A key glued to any prefix is sensitive too,
  both in free text (`dbpassword=***`, `xtoken=***`) and in parsed data /
  `--json` (`NovaPassword`, `DbRootPassword`, `MetadataSecret`,
  `OS-EXT:password`, `example.com/password`, `*Authorization`), while names
  that only start with such a word stay visible (`password_expires_at`,
  `key_name`). The only exceptions are the boolean flags
  `automountServiceAccountToken` and `lock_password` (kept only when the
  value is `true`/`false`/`null`).
- Log messages are also cleaned of escape sequences (including 8-bit C1
  CSI/OSC/DCS/...), control and invisible characters; a line holding a non-colour
  escape or a backspace is cut with `[withheld: ...]` from the token that
  holds it.
- Kubernetes env entries whose `name` is such a key are redacted too
  (`name: OS_PASSWORD` / `value: ***`).
- URL credentials keep user and host (`rabbit://user:***@host:5672/`).
- `X-Auth-Token`, `X-Subject-Token` and `Authorization` headers, PEM private
  key blocks, Keystone fernet tokens and Ceph keyring keys are redacted.
- An unquoted `key = value` at the start of a line is redacted to the end of
  the line.
- qemu/libvirt secret forms: `data=`/`iv=` of a qemu `secret` object
  (`-object secret,id=...,data=***,keyid=masterKey0,...`, its JSON form and
  QMP `object-add`), the `key=` of a qemu RBD drive string
  (`rbd:pool/vol:id=openstack:key=***:mon_host=...`) and the password of an
  `iscsi://user%***@host/...` URL. `data=` outside a secret object, `id`,
  `keyid`, `format` and the master key `file` path stay visible.

Hostnames and IPs are kept because they are needed for RCA.

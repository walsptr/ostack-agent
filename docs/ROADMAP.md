# Roadmap

Target for the autonomous loop: **M0–M3** (MVP usable on RHOSP lab).
Change `TARGET` in docs/PROGRESS.md to extend.

## M0 — Scaffold & guardrails
- pyproject.toml (Python ≥3.9), `ostack-agent` + `ostack` console scripts (package `ostack_agent`), typer CLI skeleton
- config.py + `config.example.yaml` (platform, auth via clouds.yaml/app cred, nodes, ssh user)
- readonly.py with allowlist + tests proving write ops are rejected
- redact helper + tests
- tooling: ruff, pytest, bandit; `make check` runs all DoD checks
- GitHub Actions workflow running `make check`
Acceptance: `make check` green; `ostack --help` lists planned commands (stubs ok).

## M1 — Platform-agnostic OpenStack API layer
- `ostack info` for server, hypervisor, compute service, network agent, port, volume, quota
- `ostack events server <id>` with request_id per action
- compact text output + `--json`; tests with recorded fixtures (no live cloud needed)
Acceptance: all commands work against fixtures; output ≤ ~40 lines by default.

## M2 — RHOSP 17.1 adapter
- platform/base.py interface; platform/rhosp.py implementation
- `ostack logs` (grep by req-id, since, node; reads /var/log/containers/<svc>)
- `ostack cp-health` (pcs status, podman ps unhealthy, galera/rabbit summary)
- `ostack node` whitelisted checks
- node-wrapper/ostack-node-wrapper.sh (ForceCommand) + install doc + tests (bats or pytest+subprocess)
- normalize.py for RHOSP log formats
- detect.py: rhosp detection
- cp-health parser/verdict hardening (follow-up): cross-check the configured
  controllers against `pcmk.online` (count-based, crm_mon names may differ from
  ssh aliases); parser coverage for `Failed Fencing Actions:`, continuation
  lines, `Inactive Resources:` and clone `Stopped: [ ... ]`; `RemoteOFFLINE` /
  `GuestOFFLINE` node states; podman `Up ... (starting)` as its own count;
  the 300-character per-line clip of `cp` output (long failed-action lines)
Acceptance: fixture-based tests pass; wrapper rejects non-whitelisted input.

## M3 — Skills (MVP end-to-end)
- .claude/skills/openstack-info, trace-request-id, check-control-plane, openstack-rca
- openstack-rca: workflow (symptoms → timeline → hypotheses → evidence → conclusion),
  RCA report template, references/rhosp.md
- README: setup on director/bastion, reader app credential with GET access rules, ssh wrapper
Acceptance: skills only reference `ostack` commands; a documented manual test scenario
(e.g. instance stuck in ERROR / No valid host) is walkable end-to-end with fixtures.

## M3.5 — lab fixes (from RHOSP 17.1 lab test 2026-11-29)
Source: `docs/lab-tests/2026-11-29-rhosp17.1.md` (issue IDs I-n). One task each.
- Log timestamps without zone (I-3): `normalize.py` must not label naive
  timestamps as UTC. Add `log_timezone` (IANA name or `+HH:MM`, default
  `UTC`) per config (optionally per node) and convert to UTC; `--since` filters
  on the converted time. Acceptance: fixture lines `2026-11-29 09:44:05.325`
  with `log_timezone: "+07:00"` normalize to `2026-11-29T02:44:05.325Z`;
  `--since 1h` excludes lines older than 1h in real UTC; README documents it.
- Placement log path (I-4): wrapper + adapter use `placement/placement.log`;
  wrapper protocol stays v2 or bumps with INSTALL.md table updated.
  Acceptance: wrapper test resolves `placement-api` to the new path;
  `ostack logs placement-api` reads it in fixture tests.
- Runtime guard for the operator's Claude Code (I-2): ship a runtime
  permission profile `runtime/claude-settings.json` that allows without a prompt
  `Bash(ostack:*)`, `Bash(ostack-agent:*)`, `Read`, `Grep`, `Glob` and denies
  `Bash(openstack:*)`, `Bash(oc:*)`, `Bash(ssh:*)`, `Bash(scp:*)`,
  `Bash(curl:*)`, `Bash(wget:*)`, `Bash(podman:*)`, `Bash(sudo:*)`, `Edit`,
  `Write`, `NotebookEdit`, `WebFetch`. It is NOT placed at the repo root
  `.claude/settings.json`, because that file also governs the development
  agents (coder/tester need Edit, Write, pytest, ruff; `loop.sh` would break).
  README "Run the agent" tells the operator to start Claude Code on the agent
  host with `claude --settings runtime/claude-settings.json` (or to copy it to
  `.claude/settings.json` in the deployed copy only). Claude CLI merges
  settings (user, project `.claude/settings.json`, `.claude/settings.local.json`,
  `--settings`), so a local file could re-allow what the profile denies: in the
  operator's copy on the director, `runtime/claude-settings.json` is copied to
  `.claude/settings.json` and there must be no `.claude/settings.local.json`
  (and no permissive user-level allow rules); README explains the merge, the
  copy step and a check (`ls .claude/settings.local.json` must fail). For a
  lab re-test, the new reader credential is created with a short
  `--expiration` (1-2 days) and revoked afterwards. Acceptance: a test loads
  the JSON, asserts the exact allow list, that every deny entry above is
  present, that no allow entry is a generic shell (`Bash(*)`, `Bash(bash:*)`,
  `Bash(sh:*)`, `Bash(python*:*)`, `Bash(env:*)`), and that the repo root has
  no `.claude/settings.json` with these denies; README mentions the profile,
  the copy to `.claude/settings.json` in the deployed copy, the merge warning,
  the "no `.claude/settings.local.json`" rule and the short `--expiration`.
- README/DECISIONS honesty on server-side read-only + cloud owner options
  (I-1, I-2): README states that on RHOSP 17.1 defaults
  (`enforce_new_defaults=False`) the `reader` role is NOT blocked server-side
  for writes in nova/neutron/cinder (lab evidence), that access rules need
  `[keystone_authtoken] service_type` on every service, and that the `ostack`
  guard (`readonly.py`), the runtime permission profile and the node wrapper
  are the primary read-only layers. A cloud owner section documents a policy
  override that denies writes to `reader` (example `policy.yaml` snippet for
  a few nova/neutron/cinder write rules, e.g. `"os_compute_api:servers:create":
  "rule:project_member_api and not role:reader"` style, delivered through
  TripleO `NovaApiPolicies`/`NeutronApiPolicies`/`CinderApiPolicies`), with
  warnings: cloud configuration change by the owner, requires `overcloud
  deploy`, must be tested in a lab with the negative-test commands from the
  lab report, and can break users who hold both `member` and `reader`.
  Credential handling: reader credential only in `clouds.yaml` with
  `chmod 600`, short expiry, and revoked after testing (`openstack application
  credential delete`, human step). Acceptance: README test asserts the
  "not blocked server-side" statement, the policy override example with its
  warnings, `chmod 600` and the revoke step; no remaining claim that `reader`
  alone is read-only.
- `info agent` empty-by-policy warning (I-5): when the agents list is empty,
  print `(no agents visible; network agents usually need admin, the list may
  be filtered by policy)`; JSON gets a `note`. Acceptance: fixture test for
  empty list.
- `cp-health` 17.1 verdict (I-7): `redis-bundle` and `ovn-dbs-bundle` are
  optional (reported if present, not "missing"); a clone stopped only on nodes
  where it is not meant to run (`compute-unfence-trigger` on controllers) is
  not a problem; add the scrubbed real 17.1.13 `crm_mon` output as fixture.
  Acceptance: the fixture yields `OK` except for the genuinely stopped VIP,
  which still yields `DEGRADED` with `stopped: ip-<vip> Stopped`.
- Rotated logs for `--req-id` (I-6): wrapper `grep-req` optionally searches
  `<file>.1` (plain) in addition to the current file (no `.gz`, no caller
  path). Acceptance: wrapper test with a fixture `.1` file; still refuses
  symlinks; output limit unchanged.
- Skill notes (I-8, I-9, I-11): trace-request-id/openstack-rca note stale
  req-ids on nova-api `OPTIONS /` lines; README + skills require all
  controllers in the inventory (scheduler/conductor/placement run on any of
  them); add `ostack info flavor <id>` (GET flavor + extra_specs, readonly
  allowlist + access rule) or record why not. Acceptance: skill lint passes;
  README config example lists 3 controllers.
- TripleO sshd persistence (I-10, I-12): INSTALL.md states that TripleO
  `sshd_config` has no `Include sshd_config.d`, so the Match block goes at the
  end of `sshd_config` and a later `overcloud deploy` may overwrite it;
  document the persistent route (TripleO `SshServerOptions`/extra config) and
  the `/etc/issue` banner on stderr. Acceptance: doc test checks the notes.

## M3.6 — lab fixes round 2 (from RHOSP 17.1 retest 2026-11-29)
Source: `docs/lab-tests/2026-11-29-rhosp17.1-retest.md` (issue IDs N-n). One task each.
- `--req-id` window (N-1): with `--req-id` and no explicit `--since`, either
  search a wider default (e.g. `7d`, still capped) or print the window used,
  e.g. `(no matching log lines in the last 1h; use --since to search older
  logs)`. Acceptance: CLI test for both the message and the JSON `note`;
  skills tell to pass `--since` covering the event `start_time`.
- `cp-health` pacemaker bundle leftovers (N-2): podman containers whose name
  is a pacemaker bundle replica (`<bundle>-podman-N`, `<bundle>-N`) in state
  `Created` or `Exited (0)` on a controller are not counted as problems when
  pacemaker reports that replica healthy elsewhere; shown as an info count.
  Acceptance: fixture with `rabbitmq-bundle-podman-1|Created` and
  `ovn-dbs-bundle-podman-1|Created` plus the real crm_mon fixture yields only
  the genuine `ip-<vip> Stopped` reason.
- Real crm_mon fixture test (N-6): `tests/fixtures/rhosp/cp/crm_mon_rhosp171_real.txt`
  is parsed through the adapter cleaning path (`clean_line` + `parse_crm_mon`)
  and asserts quorum, 3 online controllers, 5 healthy bundles, no missing
  bundles, only `ip-192.0.2.16 Stopped`, unfence clone ignored.
- Runtime profile docs (N-3, N-4): README states that (a) project
  `.claude/settings.json` allow rules are ignored until the workspace is
  trusted (deny rules still apply), so `claude --settings
  runtime/claude-settings.json` is the primary way; (b) Claude Code also
  auto-approves its built-in read-only commands (`id`, `ls`, `cat` inside the
  working directory, ...), also inside compound commands, so the profile is
  not an "ostack only" allowlist: the deploy copy must hold no secrets and
  the session must start there. Remove the "allows only ostack" wording.
  Acceptance: README test checks both statements and the wording.
- Log message length (N-5): raise the per-message clip for `--req-id`
  results (or keep the tail of the line: `status: NNN` and the end of
  `RequestGroup(...)`), within the output budget. Acceptance: fixture line
  of 600 characters keeps `required_traits=...` and `status: 400` in text
  and JSON output.
- (O-1 moved out of the roadmap on 2026-11-29, human decision (c): it is a
  manual lab test, tracked under "Pertanyaan terbuka" in `docs/DECISIONS.md`;
  it never blocks the loop.)

## M4 — RHOSO 18 adapter
- Runtime host hardening: dedicated OS user `ostack-agent` (first M4 task,
  before any RHOSO work). The runtime agent runs on the director (or a
  bastion) as its own OS user `ostack-agent`, never as `stack`.
  - `runtime/setup-runtime-user.sh`: idempotent, run by a human with sudo.
    Creates user `ostack-agent` without sudo rights, home mode 0700; a deploy
    copy of the repo and a venv owned by that user; a reader `clouds.yaml`
    (mode 600) and a dedicated ssh key for `ostack-ro` in that user's home.
    The user cannot read `/home/stack` (`overcloudrc`, `*-passwords`,
    tripleo-admin key). The script never prints or generates cloud secrets
    (the operator puts the reader app credential in place) and fails safely
    when run twice or when the user already exists.
  - README: written verification steps — as `ostack-agent`,
    `cat /home/stack/overcloudrc` and `ssh tripleo-admin@<node>` must fail;
    `ostack detect`, `ostack info`, `ostack logs` and `ostack cp-health` must
    work. README states that the runtime profile
    (`runtime/claude-settings.json`) is the second layer and the primary
    boundary is this OS user (N-4).
  - Acceptance: `bash -n` and shellcheck (skipped when absent) on the script;
    tests on the script content (no sudo grant, 0700 home, 600 clouds.yaml,
    idempotency guards) and on the README statements above.
  - Later manual lab test (not a loop task): run the script on the director,
    then repeat retest section 2.1 (O-1) as `ostack-agent`.
- platform/rhoso.py: oc logs, CR status (OpenStackControlPlane, DataPlaneNodeSet), EDPM ssh
- RBAC doc: ServiceAccount with view + pods/log, no exec, no secrets
- references/rhoso.md, detection, fixtures

## M4.5 — Operator launcher (`ostack chat`, `ostack ask`)
One task (split by the planner if needed). The operator starts the agent
with `ostack chat` instead of typing the `claude` command line by hand.
- Separate module `src/ostack_agent/launcher.py`. The read tools (`api/`,
  `platform/`, `normalize`, `cphealth`, `readonly`, `redact`, ...) never
  import it. No new LLM library or dependency: it only runs the `claude`
  binary.
- Deploy root: the directory that holds `.claude/skills/` and
  `runtime/claude-settings.json` (default `~/ostack-agent`, configurable in
  `config.yaml`); both must exist, otherwise fail.
- `ostack chat`: `os.execvp` of `claude --settings
  <deploy-root>/runtime/claude-settings.json`, cwd = deploy root, `PATH`
  starts with the venv `bin` directory (the one holding the running
  `ostack`) so the skills can call `ostack`.
- `ostack ask "<question>"`: `claude -p --settings <profile>` with the
  question; stdout passed through, exit code passed through. `--json` adds
  `--output-format json`. The question must never be parsed by `claude` as
  an option: pass it on stdin (or after a `--` separator verified to work
  with the installed CLI); a question starting with `-` is a test case.
- Checks before running (failure = clear message on stderr, exit 1,
  `claude` never started):
  - `claude` binary found on `PATH` (resolved with `shutil.which`, run by
    absolute path);
  - the runtime profile exists and its sha256 equals the expected hash of
    the repo version (constant in `launcher.py`, a test asserts it matches
    `runtime/claude-settings.json`);
  - no `<deploy-root>/.claude/settings.local.json`;
  - not running as root (euid 0) or as user `stack`. `--allow-user <name>`
    only for lab tests: prints a warning on stderr, only allows that exact
    user name, and never allows root.
- No way to pass free arguments to `claude`: argv is built from a fixed
  list; `--dangerously-skip-permissions`, `--permission-mode`, another
  `--settings`, `--add-dir`, `--allowedTools` can never be sent (no
  passthrough option, no env var such as `CLAUDE_ARGS` read).
- README step 7 replaced: `sudo -iu ostack-agent` then `ostack chat`
  (plus `ostack ask` example); the manual `claude --settings ...` line stays
  only as background. CLI help and the Commands section list both.
- Acceptance: tests with `os.execvp` and `subprocess` mocked assert the
  exact argv, cwd and `PATH` for `chat`, `ask` and `ask --json`; one test
  per failing check (no claude, missing profile, hash mismatch,
  `settings.local.json` present, root, `stack`, `--allow-user root`) proves
  `claude` is not started and exit code is 1; question starting with `-` or
  containing `--dangerously-skip-permissions` is not an argv option; an
  AST/import test proves no read-tool module imports `launcher`.

## M4.6 — Node wrapper installer (Ansible)
One task (split by the planner if needed). The operator installs the node
wrapper with Ansible instead of following `node-wrapper/INSTALL.md` by hand.
The agent never runs these playbooks: no `ostack` command, skill or launcher
path calls `ansible`/`ansible-playbook`, and the runtime profile keeps them
denied.
- `node-wrapper/install.yml`, run by the operator as `stack` with the
  TripleO inventory (`tripleo-ansible-inventory.yaml`). RHOSO 18 EDPM nodes
  use their own inventory (documented, same playbook).
- Inputs (variables, all required, fail early with a clear message):
  - public key of `ostack-agent`: a file path; the content must be exactly
    one `ssh-ed25519 <base64> [comment]` line (no options, no other key
    type, no newline injection);
  - agent source address for `from="..."` (validated as an IP address);
  - target group (`Controller`, `Compute`, or a group name given by the
    operator for EDPM).
- Steps are exactly INSTALL.md (values come from one shared vars file or are
  checked against INSTALL.md by tests):
  - user `ostack-ro` (no password, home root-owned as in INSTALL.md);
  - wrapper `/usr/local/bin/ostack-node-wrapper` copied from the repo,
    owner/mode as INSTALL.md, sha256 equal to the repo file;
  - `/etc/ssh/authorized_keys/ostack-ro` owned by root with
    `restrict,from="<addr>",command="/usr/local/bin/ostack-node-wrapper"`;
  - ACLs only on the log directories of the INSTALL.md table that exist on
    the node;
  - `/etc/sudoers.d/ostack-ro` only on controllers, exactly the two rules,
    `validate: visudo -cf %s`;
  - `Match User ostack-ro` block appended at the end of `sshd_config`
    (TripleO has no `Include`; stop if an `Include` line is present), with
    `backup: true` and `validate: sshd -t -f %s`.
- `serial: 1`; sshd reloaded only when its config changed (handler);
  idempotent (second run = 0 changed); `--check` supported (no task fails
  or changes anything in check mode).
- Verification per node at the end: `sshd -T -C user=ostack-ro,...` shows
  the forcecommand and authorizedkeysfile; `sshd -T -C user=root,...`
  (passwordauthentication, permitrootlogin, banner, x11forwarding,
  acceptenv) is identical to the value captured before the change, otherwise
  restore the backup and fail; wrapper `version` over ssh from the agent
  host. The `ostack-agent` private key is not readable by `stack`, so this
  last check runs on the agent host as `ostack-agent` (for example
  `become_user: ostack-agent` delegated to localhost) and never copies the
  key.
- Separate `node-wrapper/uninstall.yml` removes everything: Match block,
  authorized_keys file, sudoers file, ACLs, wrapper and user, with the same
  sshd validation and root-settings comparison.
- INSTALL.md: Ansible section with the command line, inputs, the reminder to
  re-run after each `overcloud deploy` (it can remove the Match block), and
  the manual steps kept as reference.
- Acceptance: `ansible-playbook --syntax-check` on both playbooks (skipped
  when ansible is absent), `ansible-lint` when present, and tests that the
  playbook values equal INSTALL.md and the wrapper (log paths, both sudoers
  rules, Match block lines, authorized_keys options, wrapper path); test that
  the public key validation rejects a non-ed25519 key, a key with options and
  a multi-line file.

## M4.7 — Reader credential helper (`runtime/create-reader-credential.sh`)
One task (split by the planner if needed). The operator creates (and
revokes) the reader application credential with one script instead of
copying the ID and secret by hand (README steps 2 and 3). The agent never
runs this script: no `ostack` command, skill or launcher path calls it,
and the runtime profile keeps `openstack`/`sudo` denied.
- Run by the operator as `stack` on the director after `source
  ~/overcloudrc` (refuse root, refuse user `ostack-agent`; fail early with a
  clear message when `OS_AUTH_URL` or the `ostack-agent` OS user / its
  `~/.config/openstack` directory is missing).
- Default mode: `openstack application credential create <fixed name>
  --role reader --expiration <now + 2 days, UTC>` (optional
  `--expires-in-days N`, bounded; optional `--access-rules FILE`, path (a)
  of README step 2; never `--unrestricted`). An existing credential with the
  same name → stop and point to `--revoke` (no silent replace).
- Optional `--dedicated-user <project>`: create (or reuse) a Keystone user
  `ostack-agent` that holds only the `reader` role in that one project, and
  create the credential as that user, not as admin. Any password needed to
  act as that user is random, in memory only, never in argv (process list),
  output or a file, and is not kept after the run.
- Secret handling: the credential output is piped straight into
  `sudo -n -u ostack-agent` running a fixed writer (writer code fixed in the
  script, never built from input; the secret only travels on stdin, never in
  argv or env of another user's process). The writer, as `ostack-agent`,
  writes `~/.config/openstack/clouds.yaml` with `umask 077`, `mktemp` in the
  same directory then `mv`, refuses a symlink (file or directory), replaces
  only the agent's cloud entry and keeps other entries. The secret is never
  printed to the terminal, a log, or a temporary file owned by `stack`, and
  `set -x`/xtrace is forced off. If the write fails, the just-created
  credential is deleted.
- `--revoke`: delete the credential (and, with `--dedicated-user`, as that
  user) and remove the agent's entry from `clouds.yaml`; idempotent.
- Output only: credential name, expiry date, `clouds.yaml` path (revoke:
  name and path). Exit codes 0 ok, 1 failed, 2 usage error.
- README steps 2 and 3: the script is the primary way; the manual commands
  stay as reference.
- Acceptance: `bash -n` and shellcheck (skipped when absent); tests run the
  script with a fake `openstack` (and a fake `sudo`) on `PATH` that emits a
  known secret, and assert the secret never appears on stdout/stderr, in
  argv of any fake call, or in any file except the target `clouds.yaml`
  (mode 600); tests for refusal as root/`ostack-agent`, symlink target,
  existing-name stop, cleanup on writer failure, `--revoke`, bounded
  expiry, and that no `ostack`/skill/launcher path references the script.

## M5 — Agent app (own TUI, multi-LLM)
Kolla moved to M6 and headless alert RCA to M7 (human decision 2026-12-02).
This milestone reverses the M4.5 rule "no new LLM library, the launcher only
runs the `claude` binary" for the `ostack-agent` entry point only (see
docs/DECISIONS.md). The read tools (`api/`, `platform/`, `normalize`,
`cphealth`, `readonly`, `redact`, ...) never import `agent/`, `tui/` or a
provider module (AST/import test, as for `launcher`).
1. Entry split: `ostack-agent` = agent app (no args → chat, `ask`), `ostack`
   = read-only tool CLI.
   - Remove `Bash(ostack-agent:*)` from `runtime/claude-settings.json`; update
     `tests/test_runtime_settings.py` (allow list, `ALLOWED_BASH_PREFIXES`) and
     `launcher.PROFILE_SHA256` (its test must stay green). The skills and the
     runtime profile only ever call `ostack`.
   - `ostack chat` / `ostack ask` keep working during the transition (or move
     to `ostack-agent` with a short deprecation message; planner decides,
     recorded in DECISIONS). Until the TUI exists, `ostack-agent` with no args
     runs the current `chat` launcher.
   - AGENTS.md section 2, README Commands and CLI help updated to the split.
2. Agent core (`ostack_agent/agent/`, no UI):
   - Provider interface: stream text, tool calls, usage (tokens).
   - Loop with max steps and wall-clock timeout (both bounded in config).
   - Tools:
     - `ostack(argv: list[str])`, executed in-process through the CLI app
       with a subcommand allowlist (`detect`, `info`, `events`, `logs`,
       `cp-health`, `node`); no shell, no `chat`/`ask`/agent recursion,
       argv items validated (strings, bounded count/length, no control
       characters). The existing `readonly` guard and output limits still
       apply; the output returned to the model is the same redacted text.
     - `load_skill(name)` / `read_reference(path)`: only files under
       `.claude/skills/` (resolved path must stay inside it, no symlinks
       out, size-bounded).
   - Transcript kept in memory only; export to markdown on request (redacted,
     written with `umask 077`, never overwrites without asking).
3. Providers (config section `agent:` in `config.yaml`, validated like the
   rest; secret-looking keys or values rejected):
   - `openai-compat`: `base_url`, `model`; the API key is read from an env
     var whose NAME is in config (`api_key_env`), never the key itself.
     https required except for loopback (local model); no new dependency
     (stdlib HTTP client) unless a decision says otherwise.
   - `claude-code`: drives `claude -p --output-format stream-json` with
     `runtime/claude-settings.json` and the launcher preflight checks, session
     resume; tool calls are rendered, but executed by the Claude CLI under
     the runtime profile (the agent core does not execute them).
4. TUI (`ostack_agent/tui/`, optional extra `ostack-agent[tui]`, Textual or
   prompt_toolkit, must run on the director's Python 3.9): chat pane with
   streaming, collapsible tool-call blocks (command + redacted output),
   status bar (platform, cloud, provider/model), slash commands `/model`,
   `/clear`, `/export`; Ctrl-C cancels the current turn. Without the extra
   installed, `ostack-agent` prints how to install it (or falls back to a
   plain line-based chat; planner decides).
5. Eval harness: `ostack-agent eval` runs fixture scenarios (e.g.
   no-valid-host) against a provider and scores the report (root cause
   confirmed, evidence lines real, i.e. present in the fixture output). Uses
   only scrubbed fixtures under `tests/fixtures/`; never a live cloud.
6. README + skills: provider setup, data-egress warning (logs and command
   output go to the LLM provider; use a local model for air-gapped sites),
   security model per provider (`claude-code`: Claude CLI permission
   profile; `openai-compat`: in-process tool allowlist + `readonly`).
- Acceptance (per task, on top of the DoD): providers tested with a fake
  provider / fake HTTP server and a fake `claude` binary (no network, no
  real API key in tests); tests that a disallowed subcommand, `chat`/`ask`
  recursion, a shell metacharacter argv and a path outside `.claude/skills`
  are refused; the API key value never appears in config, transcript,
  export, logs or error messages; read-tool modules do not import the agent.

## M5.1 — lab fixes round 3 (from RHOSP 17.1 lab test 3, 2026-12-07)
- R3-4 (High): `node-wrapper/install.yml` appends a second `Match User
  ostack-ro` block on a node where the block was added by hand (INSTALL.md
  step 4, no `# BEGIN/END` marker); the "last block" check only counts the
  markers, so the duplicate passes. `uninstall.yml` would leave the unmarked
  block behind. Fix: adopt an unmarked block that is exactly the INSTALL.md
  block and the last block of `sshd_config` (replace it by the marked block,
  backup + `sshd -t` validation + the existing root-settings check); stop
  without any change for any other unmarked `Match User ostack-ro`
  (different lines, not last, more than one). `uninstall.yml` stops before
  any change when an unmarked block is present. Works and shows a diff in
  `--check --diff`; second run 0 changed.
  Acceptance: tests with sample `sshd_config` contents (unmarked exact block
  last → adopted, one marked block; unmarked block not last / different /
  twice / marked + unmarked → stop, file unchanged; no block → append as
  today; marked block → unchanged), playbook values still equal INSTALL.md;
  INSTALL.md documents the adoption; syntax-check/ansible-lint as before.
  **Done** (commit `821e0b1`, verified on 4 lab nodes).

Remaining items (report: `docs/lab-tests/2026-12-07-rhosp17.1-round3.md`,
section 6). TripleO director context: the default sudoers of `stack` is only
`(root) NOPASSWD: ALL`, so `sudo -u ostack-agent` / `sudo -iu` need a password.
- R3-8 (High): `create-reader-credential.sh --dedicated-user` fails when the
  operator sourced the standard `overcloudrc` (`OS_CLOUD=overcloud` with
  `openstack.connect(load_yaml_config=False)` → `ConfigException`); the
  follow-up message "credential output is not valid JSON" is misleading.
  Fix: build the admin connection from the `OS_*` auth variables without
  consulting `OS_CLOUD` (or drop it from the helper's environment), and report
  the first error only.
  Acceptance: test with `OS_CLOUD=overcloud` + `OS_AUTH_URL`/`OS_USERNAME`/...
  set and no clouds.yaml → the identity step authenticates from `OS_*`; an
  identity failure prints one clear message and no "not valid JSON".
  **Done** (identity drops `OS_CLOUD`/`OS_CLOUD_NAME` before
  `openstack.connect(load_yaml_config=False)`; the writer exits 1 silently on
  empty input).
- R3-6 (Medium): `create-reader-credential.sh` uses `sudo -n -u ostack-agent`
  (writer, prerequisite check). Use `sudo -n runuser -u ostack-agent -- ...`
  (root rule only) and update the messages.
  Acceptance: tests assert the argv uses `runuser -u ostack-agent --`, no
  `sudo -u`; the prerequisite error message names the new form.
  **Done** (writer and prerequisite check use
  `sudo -n /usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i ...`).
- R3-3 (Medium): `install.yml` ssh verification uses `become_user:
  ostack-agent` from `stack`; make it work with the root-only rule (e.g.
  `become_user: root` + `runuser -u ostack-agent -- ssh ...`, fixed argv).
  Acceptance: test the verify task argv; `ostack_skip_ssh_verify` stays.
  **Done** (verify task: become root, fixed argv
  `/usr/sbin/runuser -u <agent> -- /usr/bin/env -i ... ssh ...`).
- R3-1 (Medium, doc): README `sudo -iu ostack-agent` / `sudo -u ostack-agent
  tee` → `sudo runuser -l ostack-agent` (TripleO note). Acceptance: doc test
  that README has no `sudo -iu ostack-agent`.
  **Done** (README uses `runuser`; no `sudo -iu`/`sudo -n -u ostack-agent`).
- R3-17 (Medium) read coverage — `ostack os`. Do it after R3-8, R3-6, R3-3,
  R3-1. Changes the `ostack` CLI surface and adds `openstack` (OSC) as a
  runtime tool: write a DECISIONS entry and update AGENTS.md section 2 (CLI
  surface) in the same task. OSC is not a core dependency today (minimal deps:
  openstacksdk, pyyaml, typer): install it as an optional extra (e.g.
  `[osc]`) in the venv, run the `openstack` next to the venv's Python, and
  fail with one clear line when it is missing. This is not a generic "run
  any command" feature: only the allowlisted (resource, action) pairs below.
  1. Guard: extend `readonly.check_openstack_argv` / `OPENSTACK_ALLOWED` to an
     explicit allowlist of (resource, action) pairs, actions only
     `list`/`show` (plus `event list|show`, `resource list` where named):
     server, server event, server group, flavor, image, keypair, network,
     subnet, port, router, floating ip, security group, security group rule,
     network agent, availability zone, volume, volume type, volume snapshot,
     volume backup, volume service, compute service, hypervisor, aggregate,
     host, project, quota (show), limits (show), resource provider, resource
     provider inventory/usage/trait (osc-placement, if installed), trait,
     loadbalancer/listener/pool/member/healthmonitor (if octavia), stack
     list, stack resource list, stack event list.
     ALWAYS denied (tests): console url, console log (may hold secrets;
     revisit later), server password, server ssh, stack
     show/environment/template/output, configuration show, credential(s),
     ec2 credentials, application credential, secret / secret container
     (barbican), token, object save/show, container save; any write verb
     anywhere; options that change auth/endpoint or write output to a file
     (existing guard rules).
  2. `ostack os <resource...> <list|show> [args] [--json] [--long]`: runs
     `openstack` as an argv list (no shell, `-f json`, `OS_CLOUD` from
     config, timeout 60 s, minimal env); the argv is checked by the guard
     before running; output → `redact_obj` → compact text (show: `key:
     value`, ≤ 80 lines; list: table ≤ 40 rows + "N more"), long values
     clipped; `--json` returns redacted JSON. 403/404 → one clear line (e.g.
     "403: policy denies this for the reader role — ask an operator with
     admin to run it"), never a suggestion to use admin credentials.
     `ostack os --help` lists every allowed (resource, action) pair from the
     same table.
  3. `ostack info` detail views resolve names next to IDs (flavor, image,
     project, networks in addresses, security groups, attached volumes) with
     one cached lookup per kind; a lookup failure → ID only, never an error.
  4. Runtime/provider: `os` added to the openai-compat tool allowlist; the
     runtime profile is unchanged (`Bash(ostack:*)` already covers it;
     `Bash(openstack:*)` stays denied).
  5. Skills: `openstack-info` gets a table "question → `ostack os ...`";
     `openstack-rca` and `references/rhosp.md`/`rhoso.md` use `ostack os`
     where it gives evidence (e.g. `ostack os port show`, `ostack os resource
     provider usage show`, `ostack os volume show`).
  6. Tests: every allowed pair builds the exact argv; every denied item and
     write verbs rejected; redaction on fixture JSON with planted secrets;
     table/list truncation; 403 message; name resolution with a fake cloud;
     sync test between the guard table, the `--help` text and the skill
     table. Lab check next round: run each allowed pair once with the reader
     credential, record 200/403.
  7. Install: `runtime/setup-runtime-user.sh` installs the `[osc]` and
     `[tui]` extras by default (also closes R3-2), with an option to skip
     them (e.g. `--no-extras`); README says so.
     **Done** (one pip command `"$DEPLOY_DIR[osc,tui]"`; `--no-extras`
     installs the package alone; an existing venv is skipped with a manual
     pip hint; pip failure suggests `--no-extras` / `openstack_cli`).
  8. Optional config `openstack_cli: /usr/bin/openstack` as a fallback when
     pip cannot reach the package index: absolute path only, validated
     (regular file, executable, not a symlink to a writable location — same
     checks as the claude launcher), the value is never echoed in errors;
     default = the `openstack` next to the venv's Python. The binary is
     resolved once and run by absolute path, like the claude launcher.
     Acceptance: tests for default resolution, valid/relative/missing/
     non-executable `openstack_cli`, error text without the value, and the
     absolute path in the built argv; setup script tests for default extras
     and the skip option.
  Split into several loop tasks (guard → command → name resolution →
  provider/skills).
  **Done** (parts 1, 1b, 2a–2c, 3a–3c, 4, 5a, 5b and 7; item 8 with 2a;
  lab check of each pair is left for the next lab round).
- R3-10 (Medium): when a command is denied the agent suggests widening the
  permissions (allowlist `ssh`/`openstack`, `/permissions`). The system prompt
  and skills must say: never suggest changing permissions or the allowlist;
  offer the matching `ostack` command or ask the operator to run the command
  themselves. Acceptance: prompt/skill text locked by tests.
  **Done** (rule 7 in `SYSTEM_PROMPT` and the same sentence in all four
  `SKILL.md`; tests lock the phrases and scan prompt, skills and references
  for widening advice).
- R3-11 (Medium): project `reader`: `ostack info service`/`hypervisor` → 403,
  `ostack info agent` → empty without a note. Print a clear "not allowed by
  policy for this credential" / "empty: may be filtered by policy" line;
  README documents the limit (system-scope reader or a policy override is the
  cloud owner's choice); the agent never asks for admin credentials (see
  M5.2 persona). Acceptance: tests for the 403 and empty-result messages.
  **Done** (`Forbidden`/`FORBIDDEN_MESSAGE` in `api/client.py` for
  `ostack info`/`events`, no policy name or token, no widening advice; the
  empty-result note already existed as `agent_fields.EMPTY_NOTE`).
- R3-12 (Low): `runtime/claude-settings.json` `Glob(./**)` is ignored by
  Claude CLI 2.1.337 ("use Read(./**)"); update the profile and its tests.
  **Done** (Glob rule dropped, `Grep(./**)` kept until the next lab round).
- R3-9 (Low): the "`~/.claude/settings.json` exists" warning fires on a file
  without permission rules (`{"theme":"auto"}` written by the CLI at login);
  warn only when `permissions` has `allow`/`additionalDirectories` or the file
  cannot be parsed. Acceptance: tests for both cases.
  **Done** (allowlist: top-level only `$schema`/`theme`/`permissions`;
  `permissions` only `deny`/`ask`, empty `allow`/`additionalDirectories`,
  `defaultMode: "default"`, `disableBypassPermissionsMode: "disable"`;
  anything else, duplicate keys, symlink/non-regular file, > 64 KiB or a
  read error warns; read with `O_NOFOLLOW|O_NONBLOCK`; content never
  printed).
- R3-2 (Low): `setup-runtime-user.sh` does not install the `[tui]` extra.
  Covered by R3-17 item 7 (extras `[osc]` + `[tui]` by default, skip option).
  **Done** (with R3-17 item 7).
- R3-5 (Low): the adopted block keeps the old manual comment
  `# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)` above it;
  adopt/uninstall should remove that exact comment line when it directly
  precedes the block. Acceptance: filter tests.
  **Done** (`LEGACY_COMMENT` dropped by `ostack_sshd_adopt` and by the new
  `ostack_sshd_strip_legacy_comment` task of `uninstall.yml`; an install
  re-run on an already adopted node leaves it, see DECISIONS).
- R3-7 (Low): ACL task per `*.gz` file is slow (uninstall `--check` > 10 min
  on a compute); use one `setfacl -R`-style task or a find-based batch with
  check-mode support. Acceptance: tests of the task shape; idempotent.
  **R3-7a Done** (`uninstall.yml`: read-only `getfacl` per service directory,
  pure filter `ostack_acl_entry_paths` in `filter_plugins/ostack_acl.py`,
  `setfacl --physical -x` in batches of 200 without `-R`, check-mode report
  task; see DECISIONS). **R3-7b Done** (`install.yml`: read-only `find` +
  `getfacl` per service directory, pure filter `ostack_acl_grant_paths`,
  `setfacl --physical -m` / `-d -m` in batches of 200 without `-R`,
  check-mode report task). **R3-7c Done** (`uninstall.yml`: the
  `ostack_log_acl_paths` join is a double-quoted YAML string like
  `install.yml`; static test for both playbooks and a multi-directory ACL
  integration test). **R3-7 Done.**
- R3-13 (Low): `ostack-agent ask` prints progress text ("Sedang menelusuri
  ...") before the final answer; covered by M5.2 item 10.
  **Done** (see M5.2 item 10).
- R3-14 (Low): `ostack chat`/`ostack ask` print a deprecation note pointing to
  `ostack-agent` (stderr). Acceptance: test.
  **Done** (one fixed stderr line from the `ostack` typer commands only,
  after the nesting guard; `ostack-agent` falls back to `cli.run_chat` /
  `cli.run_ask`, which print no note).
- R3-15 (Low, doc): INSTALL.md example group `Compute`; note that TripleO
  inventories may name it `ComputeInstanceHA` (any role group works).
  **Done** (INSTALL.md: `ComputeInstanceHA` example, any role group, read-only
  `ansible-inventory --graph`; non-UTF-8 log names skipped by the ACL filter).
- R3-4 follow-ups (Low, from review): stale read before the adopt copy,
  `{{` in sshd_config not tested end to end, wildcard `Match User ostack-*`,
  CRLF, long lines.
  **Part a done** (second read of `sshd_config` right before the adopt copy
  in `install.yml` and the comment-strip copy in `uninstall.yml`, stop with a
  fixed message on any byte change; `{{ 7*7 }}`/`{% raw %}` kept verbatim,
  tested end to end). **Part b done** (`ostack_sshd_scan` counts earlier
  `Match all`/wildcard `Match User` lines in `wildcard`, `install.yml` only
  warns with the count; CRLF files adopted with an LF block, recorded in
  DECISIONS and tested; long lines of both playbooks rewrapped, max 100).
  **Done**.

## M5.2 — TUI polish & agent persona (from RHOSP 17.1 lab test 3, 2026-12-07)
The lab TUI works but feels not interactive enough. Items (operator request):
1. Launch banner (like Claude Code's): ASCII art "ostack-agent" as a constant
   (no figlet dependency), below it version, `platform | cloud | provider |
   model`, short tips (`/help`, Esc to cancel, Ctrl-D to quit). Compact
   version for narrow terminals (< 80 columns). Honour `NO_COLOR`.
2. Progress indicator while the agent works: spinner + elapsed time + current
   phase from stream events ("berpikir…", "membaca skill openstack-rca",
   "menjalankan: ostack logs nova-api --since 1h"). Answer text streamed token
   by token.
3. Markdown rendering (headings, bold, lists, tables, code blocks) of answers,
   also while streaming.
4. Compact tool-call block per command: "▸ ostack cp-health  2.1s  exit 0",
   expandable to show the (redacted) output; denied/failed commands in a
   different colour.
5. Input: history (Up arrow), multi-line (Alt+Enter), slash-command
   autocomplete (`/help /clear /export /model /exit`), placeholder with an
   example question.
6. Clear cancel: Esc/Ctrl-C shows "dibatalkan" and returns to the input;
   Ctrl-D asks for confirmation.
7. Status bar: last response time and token/usage when the provider sends it.
8. Persona: provider `claude-code` uses the ostack-agent system prompt
   (`--append-system-prompt`, present in Claude CLI 2.1.337 — checked in the
   lab) and `openai-compat` uses the same prompt: identity "ostack-agent", a
   read-only OpenStack operations assistant; offers only ostack capabilities
   (info, cp-health, logs, trace, RCA); answers in the user's language; never
   suggests using or requesting admin credentials nor widening permissions —
   suggests the operator runs admin commands themselves (R3-10, R3-11).
   **Done** (`ostack_agent/persona.py`: `PERSONA` starts the openai-compat
   `SYSTEM_PROMPT`; `CLAUDE_CODE_PROMPT` is one fixed
   `--append-system-prompt` argument of `stream_argv`, `launcher.chat_argv`
   and `launcher.ask_argv`; interactive mode still to be checked in the lab).
9. Line mode (without the `[tui]` extra) also gets a simple banner and spinner.
10. Progress text never appears in the final output of `ask`; in `ask`,
    progress goes to stderr only (R3-13).
    **Done** (`claude-code`: stdout and `--json` `text` are the texts after
    the last tool use, falling back to the last text; `openai-compat`: the
    text of a step followed by a tool call; both print each progress text as
    one cleaned, redacted `  ... ` line on stderr before the next tool line;
    chat, TUI and `/export` unchanged).
11. TUI tool block for `ostack os` (M5.1 R3-17): the header shows resource +
    name/ID + status (e.g. "▸ ostack os server show web-01  ACTIVE  0.8s"),
    body = redacted output, collapsible.
12. Chat history scroll: the conversation area scrolls (mouse wheel,
    PageUp/PageDown, Home/End, Shift+Up/Down). Auto-scroll to the bottom only
    when the view is already at the bottom; when the operator has scrolled
    up the position is never pulled down and a "↓ pesan baru" marker appears
    (click/End returns to the bottom). Long answers and expanded tool-call
    blocks stay fully readable.
    Acceptance: pilot test — content taller than the screen can be scrolled;
    streaming does not move the position while the operator is scrolled up.
13. Login from ostack-agent for the `claude-code` provider:
    - `ostack-agent login`, `ostack-agent logout`, `ostack-agent status`
      (login state, provider, model).
    - First check which subcommands the installed Claude CLI offers (e.g.
      `setup-token`) and record it in DECISIONS.
    - The token is stored in a separate file owned by the user (e.g.
      `~/.config/ostack-agent/provider-token`, mode 600, symlinks refused,
      written via mktemp → mv), NOT in config.yaml; never printed to the
      terminal or logs; passed to the `claude` subprocess through its
      environment only, for that process only.
    - Messages from Claude CLI (login, usage limits, errors) are mapped to
      neutral ostack-agent messages.
    - Provider and model STAY visible in the banner, the status bar and
      `ostack-agent status` (transparency about where data goes, for the
      operator and security).
    - README: who owns the login, and that shared use by several operators
      needs a suitable plan/account (not a personal subscription).
    - Acceptance: the token never appears in stdout/stderr/argv; file mode
      600; logout removes the token; `status` without login → clear message.
Acceptance: snapshot/pilot tests of the TUI (banner, spinner shown while
waiting, cancel, markdown rendering); the banner never exceeds the terminal
width; the persona prompt is locked by tests (does not mention code,
schedules or admin credentials as an option); Python 3.9; the read-only rules
and the `claude-code` fixed argv tests are kept (the new flag is a fixed
argument, the prompt text is a constant).

## M5.3 — install completeness (from RHOSP 17.1 lab test 3, 2026-12-07)
Steps of lab test 3 that neither `setup-runtime-user.sh` nor
`create-reader-credential.sh` covers (operator request). The loop takes this
milestone after M5.2. TripleO context: `stack` has only `(root) NOPASSWD:
ALL`; root never opens paths inside the agent's home (runuser + `env -i`
as `ostack-agent` instead). Each item records its choices in DECISIONS.
- R3-19 (point 5) public key for Ansible: `setup-runtime-user.sh` copies the
  `ostack-agent` public key to `/var/lib/ostack-agent/ostack-ro.pub` (dir
  root:root 0755, file 0644). The content is read AS `ostack-agent`
  (runuser, `env -i`), validated by a one-line `ssh-ed25519` regex, and root
  writes it to its own path (mktemp → mv); root never opens a path inside the
  agent's home. `install.yml` default public key = that path (overridable
  with `-e`).
  Acceptance: tests for the read-as-agent argv, invalid/multi-line key →
  stop without writing, modes/owner, the `install.yml` default; idempotent.
- R3-20 (point 7) Claude CLI for `ostack-agent`, automatic: installed AS
  `ostack-agent` (not root, no sudo); the official installer is downloaded
  to a file first (no `curl | bash`), then run; DECISIONS records the
  version/channel pinning options available. Skipped when already
  installed. Offline: `--claude-binary <path>` for a director without
  internet. Connectivity is checked first; failure → a clear message
  (offline option or move to a bastion). Auto-update disabled (with the
  mechanism the installed CLI supports); preflight uses the absolute path
  from the install. Operator output is neutral: "provider CLI: terpasang
  (versi X)".
  Acceptance: tests with a fake downloader/installer: download-then-run
  order, run as the agent user, skip when present, `--claude-binary`
  validation (absolute, regular, executable), offline failure message,
  auto-update setting applied.
- R3-21 (point 3) `config.yaml` from the TripleO inventory: group
  `Controller` → role controller, `Compute*` → compute, ctlplane IPs;
  `platform: rhosp`, `cloud` from the credential step, `ssh_user:
  ostack-ro`, `log_timezone` from node facts (read through Ansible),
  `agent: provider: claude-code`. Shows a preview and asks for confirmation;
  written AS `ostack-agent`, mode 600; an existing config is not overwritten
  without `--force` (backup first). Validated with `config.parse_config`.
  Acceptance: tests with fixture inventories (incl. `ComputeInstanceHA`,
  missing ctlplane IP → stop), preview/confirm, no overwrite without
  `--force`, backup, `parse_config` passes; no real hostnames in fixtures.
- R3-22 (point 4) `~/.ssh/config` and `known_hosts` of `ostack-agent`: host
  keys are fetched through Ansible from `/etc/ssh/ssh_host_ed25519_key.pub`
  of each node (the already trusted tripleo-admin channel), NOT
  ssh-keyscan/TOFU. `known_hosts` written as `ostack-agent` (600).
  `~/.ssh/config` per node: `User ostack-ro`, `IdentityFile` = the ostack-ro
  key, `IdentitiesOnly yes`, `StrictHostKeyChecking yes`. Other entries are
  never overwritten without confirmation.
  Acceptance: tests that no keyscan is used, key line validation, file
  modes, existing entries kept/confirmed.
- R3-23 (point 6) one install flow `runtime/install.sh` (run as `stack`;
  refuses root and other users):
  1) `sudo runtime/setup-runtime-user.sh` (+ `[tui]`/`[osc]`, Claude CLI,
     public key);
  2) find the TripleO inventory, show the nodes per role, confirm;
  3) `install.yml --check --diff` → summary → confirm y/N → apply
     (`serial: 1`) → run again, must be 0 changed;
  4) `runtime/create-reader-credential.sh` (options passed through:
     `--dedicated-user`, `--expires-in-days`);
  5) `config.yaml` (R3-21) + ssh config/known_hosts (R3-22);
  6) `ostack-agent doctor` as `ostack-agent` (R3-24);
  7) print the next steps: `ostack-agent login`, then `ostack-agent`.
  No `--yes` for step 3 (sshd changes are always confirmed by a human);
  `--skip-nodes`, `--skip-credential`, `--skip-config`. Stops at the first
  error; safe to rerun.
- R3-24 (point 8) `ostack-agent doctor` (read-only, run as `ostack-agent`):
  checks — config valid; `clouds.yaml` owned by self, mode 600, and auth
  works (one light read call); every node answers the wrapper `version`
  over ssh; isolation (cannot read `/home/stack/overcloudrc`, `sudo -n
  true` fails); runtime profile matches its hash; provider CLI present,
  version, login state; extras `[tui]`/`[osc]` installed. Output: a
  PASS/FAIL/WARN table per check + a short hint, `--json`, exit 1 when any
  FAIL. Tests of every check with a fake runner; no write action. Add
  `doctor` to AGENTS.md entry points (DECISIONS entry).
Common acceptance: shellcheck; README content tests; `install.sh` flow with
a fake runner (step order, mandatory confirmation before apply, no root
execution inside the agent's home).

Next (scheduled in M5.4 item 2): point 9 — `setup-runtime-user.sh --upgrade`
(refresh the deploy copy and the venv; today existing items are kept, never
overwritten); point 10 — `runtime/remove-runtime-user.sh` (remove the
runtime user and `/var/lib/ostack-agent`; the Keystone user stays a
separate, explicit step).

## M5.4 — production readiness (operator request, 2026-12-07)
The loop takes this milestone after M5.3. Each item records its choices in
DECISIONS; AGENTS.md is updated when an entry point or the node wrapper
protocol changes.
1. Audit log: every chat/ask session writes to
   `~/.local/state/ostack-agent/audit.jsonl` (append-only, 600): time, the
   real operator (`SUDO_USER` / login uid — `/proc/self/loginuid`, since
   `runuser -l` clears the environment), provider + model, the question,
   every tool call (argv, exit, duration) — WITHOUT tool output and without
   secrets (through redaction, the question included). Size-based rotation;
   `ostack-agent audit [--since]` to read it. The file lives in the runtime
   user's home, so it is an operator record, not a tamper-proof log (a
   journald/syslog sink can follow later).
   Acceptance: tests that planted secrets in the question and argv are not
   written, no tool output is written, mode 600, rotation, symlink refused,
   `audit --since` filtering; Python 3.9.
2. Lifecycle (M5.3 points 9 and 10):
   - `setup-runtime-user.sh --upgrade`: refresh the deploy copy + venv +
     extras, Claude CLI to the pinned version; `config.yaml`, `clouds.yaml`
     and keys are never touched; `ostack-agent doctor` at the end.
   - `runtime/remove-runtime-user.sh`: remove the OS user and
     `/var/lib/ostack-agent`, with confirmation; plus a guide (README) to
     revoke the credential, optionally delete the Keystone user, and run
     `uninstall.yml` on the nodes.
   Acceptance: tests with a fake runner (upgrade leaves config/credential/
   key files untouched; remove asks for confirmation and refuses other
   users/root); shellcheck; README content tests.
3. Version & offline: `ostack-agent --version` (package version + commit),
   `CHANGELOG.md`, `make wheelhouse` builds an offline bundle (all
   dependencies + extras) and setup/upgrade accept `--wheelhouse <dir>`
   (pip `--no-index --find-links`).
   Acceptance: tests of the version string (commit optional when not built
   from git), the wheelhouse option argv, CHANGELOG present.
4. More log sources in the node wrapper (protocol stays compatible; the path
   table is locked by tests; ACL only on those directories): libvirt
   (compute), ovn-controller and ovn-metadata-agent (compute), neutron-server
   (controller). Paths verified in the next lab round; skills/references
   (VIF plugging, boot failures) updated so they no longer say "Unknown"
   when the log is available. Redaction covers the new sources (e.g. qemu
   command lines).
   Acceptance: wrapper tests for the new services (allowed paths only,
   traversal/symlink refused), `install.yml`/`uninstall.yml` ACL task
   tests, `ostack logs` service list + docs in sync.
5. doctor: WARN when the reader credential expires in < 24 hours, FAIL when
   it has expired.
   Acceptance: tests with a fake clock and credential metadata.

## M5.5 — lab fixes round 4 (from RHOSP 17.1 lab test 4, 2026-12-11)
Report: `docs/lab-tests/2026-12-11-rhosp17.1-round4.md` (section 7). All items
are done by the loop after the round-4 report commit (operator decision), each
with tests and the usual DoD. Suggested order: R4-1, R4-e, R4-2, R4-3, then the
Medium items, then Low.
- R4-1 (High): `runtime/install.sh`, `runtime/write-agent-config.sh` and
  `runtime/write-agent-ssh-trust.sh` set `export LC_ALL=C`; ansible-core 2.14
  on the RHEL 9 director refuses it ("Ansible requires the locale encoding to
  be UTF-8; Detected None"), so install.sh steps 2, 3 and 5 can never run.
  The error is then reported as "ansible-inventory --graph failed; check the
  inventory file" (misleading). The lab run used a temporary local patch
  (`LC_ALL=C.UTF-8`, diff in the report).
  Acceptance: every script that calls ansible / ansible-inventory /
  ansible-playbook runs it with `C.UTF-8`; the real Ansible error line is
  shown (not "check the inventory file"); a test runs real ansible-core with
  the script environment when available (else at least asserts the
  environment passed to ansible has a UTF-8 `LC_ALL`, never `C`); install.sh
  and doctor check that a UTF-8 locale (`C.UTF-8`) is available and say so
  clearly when it is not.
- R4-e (High, lab owner decision 2026-12-11): admin credential with read-only
  enforced by ostack-agent (DECISIONS entry required; AGENTS.md section 2/3
  updated in the same task). Split into loop tasks:
  1. HTTP guard: an interceptor on the keystoneauth1 Session (in-process) for
     EVERY ostack request (SDK and `ostack os`): only GET/HEAD; the single
     exception is POST to the Keystone auth path (`/v3/auth/tokens`, exact
     match on the identity endpoint). Any other request raises
     ReadOnlyViolation BEFORE it is sent. Tests with a fake transport:
     POST/PUT/PATCH/DELETE to nova/neutron/cinder/glance/keystone are refused
     and never sent; GET passes; auth passes.
  2. `ostack os` runs python-openstackclient in-process (not a subprocess)
     so the guard applies; the existing argv guard stays. The
     `openstack_cli` subprocess fallback is disabled when the credential is
     admin (the HTTP guard cannot protect it).
  3. `create-reader-credential.sh --role admin`, which requires
     `--accept-admin-risk`; the dedicated Keystone user of ostack-agent gets
     the admin role on the admin project; `--expires-in-days` stays
     mandatory (short default). README explains the risk honestly.
  4. `--all-projects` for `ostack info server|volume|port` and
     `ostack os ... list` (with paging/limit).
  5. doctor shows the credential role; permanent WARN when admin without
     server-side access rules. Banner/status: "credential: admin (read-only
     enforced by ostack-agent)".
  6. Operator isolation: README + example sudoers that only lets operators
     run `/home/ostack-agent/venv/bin/ostack-agent` as ostack-agent (no
     shell, no `runuser -l`); warning: a shell as ostack-agent = cloud admin.
  7. Skills: drop the reader-403 advice when the credential is admin; still
     never suggest a write action. The audit log records the credential role
     per session.
  Next lab round: admin negative tests (every write path refused by the
  guard before the API), `--all-projects`, hypervisor/service/agent readable,
  RCA again.
- R4-2 (High for network RCA): real `ovn-controller.log` lines use a module
  with a thread suffix (`...Z|14604|pinctrl(ovn_pinctrl0)|INFO|DHCPACK ...`);
  `normalize._VLOG_RE` only accepts `[A-Za-z0-9_.\-]+` as module, so the
  lines get no timestamp and `--since` drops them: `ostack logs
  ovn-controller` is always empty in the lab although the file has lines.
  Acceptance: vlog modules with `(<thread>)` parsed (fixture from the scrubbed
  lab line), test that such lines pass `--since`.
- R4-3 (Medium): the `[osc]` extra installs python-openstackclient only; the
  cloud has placement, octavia and heat, but osc-placement,
  python-octaviaclient and python-heatclient are missing, so 22 allowed pairs
  (resource provider*/trait, loadbalancer*, stack*) fail with "ostack:
  openstack failed (exit 2)". Add the plugins to `[osc]` (and the
  wheelhouse) or print "not installed: <plugin>" for an unknown command.
  Note: with the project reader, placement reads are 403 anyway (lab, via
  `openstack_cli`), so skills must not depend on them for a reader.
- R4-4 (Medium): doctor `provider-cli` only looks at
  `~/.claude/.credentials.json` and ignores the `ostack-agent login` token
  (`~/.config/ostack-agent/provider-token`): status says "logged in", doctor
  WARNs "not logged in; run 'claude' once ... and log in" (contradicts the
  README flow). Acceptance: a stored token counts as logged in; advice names
  `ostack-agent login`.
- R4-5 (Medium): a rerun of `install.sh` (README form `--agent-addr ...
  --skip-credential`) fails at step 5 after ~6 minutes: the config preview
  and y/N come first, then "config.yaml already exists; nothing written";
  ssh trust and doctor are skipped. An identical config should be reported
  "unchanged" (or "exists" checked before preview/prompt) and the run should
  go on. Low part: install.sh still asks y/N to apply when every `--check`
  host reports changed=0.
- R4-6 (Medium): TUI slash-command autocomplete is not discoverable: typing
  "/" shows nothing (completion exists only on Tab). Show the matching
  commands while typing "/" (popup or hint line); test.
- R4-7 (Medium, skill quality; links R3-16): the agent called the `leftover`
  `ovn-dbs-bundle`/`rabbitmq-bundle` containers a possible cause of DEGRADED
  and advised "cleaning" them, while DEGRADED came only from a Stopped VIP
  and leftover optional bundles are deliberately not counted (N-2).
  `check-control-plane` and `references/rhosp.md` must explain `leftover`
  lines and that they never decide the verdict; the agent names the lines
  that decide the verdict. Prompt/skill text locked by tests.
- R4-a (Medium): one-step login. `ostack-agent login` runs `claude
  setup-token` (absolute path from the install) in its own pty (stdlib pty,
  wide window e.g. 1000 columns), strips ANSI, extracts the login URL with a
  regex and shows it with an ostack-agent message; asks for the
  "authorization code" (no echo) and forwards it to the pty; captures the
  token with a regex and stores it as provider-token (600, mktemp → mv,
  symlink refused). The token never reaches the terminal, logs, audit, argv
  or a temporary file; the pty buffer is discarded. Timeout 10 minutes,
  Ctrl-C kills the child; unknown format → clear message + `ostack-agent
  login --manual` (today's paste flow). Check `claude setup-token --help`;
  if there is a more stable official option, use it and record it in
  DECISIONS. Tests with a fake claude: no token leak to stdout/stderr/argv/
  audit, timeout, cancel, unknown format.
- R4-b (Medium; R3-9 not finished): the `~/.claude/settings.json` warning
  fires on `{"autoUpdatesChannel": "stable"}` written by the CLI install
  (seen in line chat, after leaving the TUI and on `ask` stderr). Warn only
  for keys that change permissions/behaviour (permissions, hooks, env,
  apiKeyHelper, ...): a deny-list of dangerous keys instead of an allowlist
  of safe keys; cosmetic/update keys written by the CLI itself
  (`autoUpdatesChannel`, `theme`, ...) never warn. Tests per key.
- R4-c (Medium, UX): text in the TUI cannot be selected/copied (mouse
  capture for wheel scrolling). Selection mode: a key (e.g. F2) or `/copy`
  turns mouse capture off temporarily (status bar shows "mode seleksi"), the
  same key brings wheel scrolling back; keyboard scrolling keeps working.
  `/copy` can also copy the last answer to the clipboard when the terminal
  supports OSC 52, fallback: save to a file and show its path. Banner tips
  mention how to copy (Shift+drag / F2). Pilot test for the toggle.
- R4-d (Low): line chat: tips printed only once; the banner shows the
  configured model from the start (not "-" until the first turn), updated
  in the status when the provider reports it; line-mode spinner visible
  (spinning text + elapsed time on stderr, erased when the answer starts).
  Test that the spinner appears while waiting and never on stdout.
- R4-8 (Low): `remove-runtime-user.sh` leaves `/tmp/claude-<uid>/` and
  `/tmp/cc-socks/` of the Claude CLI behind (owned by the removed uid; a
  new ostack-agent with the same uid inherits them). Remove them (fixed
  paths, owner check, no symlink follow) or list them in the summary.
- R4-9 (Low): after the first ssh (doctor), OpenSSH `UpdateHostKeys` adds the
  rsa/ecdsa host keys to `known_hosts` and writes `known_hosts.old`: not
  TOFU (authenticated channel) but the file is no longer exactly the
  Ansible-verified set. Add `UpdateHostKeys no` to the managed block; test.
- R4-10 (Low): `setup-runtime-user.sh` rerun prints the "to add the extras,
  ... pip install '...[osc,tui]'" hint even when both extras are installed.
- R4-11 (Low): `create-reader-credential.sh` when the credential exists
  prints the right line ("already exists; remove it first with --revoke")
  and then a second, redundant "create failed; ... may exist: check ..."
  line (one error only, as R3-8).
- R4-12 (Low): low-volume logs rotated daily (libvirt `virtqemud.log`,
  `ovn-metadata-agent.log`) are often empty: `ostack logs <svc> --since 3d`
  prints "(no matching log lines)" without saying the current file is empty
  and older lines are in `<log>.1`. Read `<log>.1` for `--since` too, or
  print a note.
- R4-13 (Low, operator): `ostack os` cannot map a VIP to a service; consider
  `endpoint list` and `catalog list` in the allowlist (URLs only, redaction
  tests) and a skill hint to map VIP → endpoint when an `ip-*` resource is
  Stopped.
- R4-14 (Low): `make wheelhouse` (`pip download` of the checkout) leaves
  `src/ostack_agent.egg-info/` in the checkout (git-ignored); its PKG-INFO
  holds the README, so `test_no_agent_path_references_script` fails on the
  dev VM afterwards. Build metadata outside the source tree (temporary copy)
  or remove it after the download; test.

## M5.6 — Interactive installer (`runtime/install.sh`) (operator request, 2026-12-14)
Goal: an interactive install with choices for the operator, without changing
the core security guarantees (read-only enforced in code, root never runs the
agent, secrets never printed or logged, node changes always `--check --diff`
first). Design decisions: DECISIONS 2026-12-14 "M5.6 interactive installer".
Order: prompt framework → answers/dry-run → runtime user → credential →
LLM provider → provider command → nodes → other options → resume →
summary/log → README → lab plan.
Every task keeps the usual DoD (bash: `shellcheck` clean).

- 1 (prompt framework): shared bash functions for install.sh: step header
  `[n/N] Title`, a question with the default in `[brackets]`, validation
  with re-ask (bounded), yes/no, a choice from a numbered list, typed-name
  confirmation; colors only on a TTY and never with `NO_COLOR`; a Ctrl-C
  trap that stops before the next change and reports what was already
  applied (each step applies atomically or not at all; nothing half-written).
  Acceptance: tests through a pty (or scripted stdin) for every helper,
  invalid input re-asked, Ctrl-C at each prompt leaves no partial file.
- 2 (answers file, flags, dry-run): every choice settable by a flag or
  `--answers <file.yaml>` (no secret fields at all; validated against a fixed
  schema by a Python helper `python -I -m ostack_agent.install_answers
  validate`: unknown keys, wrong types and secret-looking keys such as
  `password`, `secret`, `token`, `api_key` are refused with one fixed line that
  never echoes values). `--dry-run` prints the plan (the summary of task 12)
  and changes nothing (no user, file, credential, node or package change; a
  test compares the file tree and the recorded commands before and after).
  No TTY and no answers file = stop with one clear line. `--yes` accepts the
  summary but never the node apply (task 9).
- 3 (runtime user, Python side): config key `runtime_user` (default
  `ostack-agent`); launcher/preflight, doctor and the sudoers example use it.
  `root` (uid 0) is refused everywhere as the runtime user. doctor: permanent
  WARN `runtime user is not a dedicated user: isolation is reduced` when it is
  not the dedicated user created by setup-runtime-user.sh (marker), FAIL for
  root. Acceptance: config validation tests, launcher tests, doctor tests.
- 4 (setup-runtime-user.sh existing-user mode): `--existing-user NAME`
  installs the deploy copy, venv, ssh key and Claude CLI in that user's home
  without changing its groups, sudo rules or shell; refuses root; idempotent;
  `--upgrade` works for both modes. Acceptance: script tests with a fake
  passwd/sudo layer, no `usermod`/`gpasswd`/sudoers change in this mode.
- 5 (install.sh runtime user step): a) dedicated user (default,
  recommended), name changeable (default `ostack-agent`, validated
  `^[a-z_][a-z0-9_-]{0,31}$`); b) existing user: when it is `stack`, has
  sudo rights, or can read an overcloudrc (checked with the doctor isolation
  probes), a strong warning `isolation lost: the agent can reach the
  director's admin credentials` and the operator must type the user name
  again; root refused. Acceptance: pty tests for each branch, warning and
  retype required, root refused.
- 6 (credential step): a) new application credential through
  create-reader-credential.sh: role reader/admin (admin → the R4-e risk
  confirmation), dedicated Keystone user or the current one, expiry
  (default 2 days, required); b) existing credential: pick one entry of an
  existing clouds.yaml (cloud NAMES only are shown, never values) and copy it
  into the runtime user's clouds.yaml through a pipe as that user (0600,
  through a writer module like `config_writer`, never a temp file), or
  convert the operator's sourced rc environment (e.g. overcloudrc) into a
  clouds.yaml entry without ever printing the password, with the warning
  `password credentials do not expire; an application credential is
  recommended`; the role (reader/member/admin) is detected with `ostack info
  credential` and shown in the summary; c) skip (doctor FAILs `clouds` until
  set). Acceptance: tests that no secret value appears on stdout, stderr or in
  the install log for every branch (planted secret strings), names-only
  listing, file mode 0600, refusal of malformed clouds.yaml.
- 7 (LLM step, after the credential step): a provider menu, default [1]:
  1) Claude (Claude CLI, subscription login) = `claude-code`; 2)
  OpenAI-compatible with presets that fill a default `base_url` the operator
  can change: OpenAI (`https://api.openai.com/v1`), Ollama local
  (`http://127.0.0.1:11434/v1`), vLLM local (`http://127.0.0.1:8000/v1`), LM
  Studio local (`http://127.0.0.1:1234/v1`), Gemini OpenAI-compatible endpoint
  (`https://generativelanguage.googleapis.com/v1beta/openai`), other (own
  `base_url`). The existing `base_url` rule stays (https, http only for a
  loopback host): a LAN endpoint without TLS is refused with a hint (https or
  an ssh tunnel). Model: typed, or picked from `GET <base_url>/models` when the
  endpoint answers (names validated with the `agent.model` rule, at most 50
  shown). API key only for providers that need it: either the fixed file
  `~/.config/ostack-agent/provider-key` of the runtime user (0600, read with
  no echo by a Python writer running as the runtime user — the key never
  passes through bash variables, argv, the environment of other processes,
  the log or the screen; temp file in the same directory + fsync +
  `os.replace`, symlink and non-regular files refused, like
  `provider_token`) or only the NAME of an environment variable
  (`api_key_env`). Never in config.yaml, the install log or the audit log.
  Connection test before saving, through the openai-compat provider (verified
  TLS, no redirects, timeouts): one small completion and one simple tool call
  with a dummy tool (no `ostack` tool runs); a failure shows a short fixed
  reason (unreachable, TLS, 401/403, model not found, no tool calls) and
  offers retry / change / skip. Data warning shown and in the summary: cloud
  providers (OpenAI, Gemini, Claude) "logs and cloud data are sent to an
  external provider"; local providers "data stays in your network; RCA
  quality depends on the model, run `ostack-agent eval` to compare". Result
  written to the `agent:` section (provider, base_url, model, and either
  `api_key_env` or `api_key_file: true` meaning the fixed file; the path is
  never configurable). Answers file: an `llm:` section without any key (in
  non-interactive mode the key comes from the key file already in place or
  the named env var). Acceptance: every preset gives the expected config;
  key never in stdout/stderr/log/config (planted key); connection test
  pass/fail against a fake server; refusal of symlinked key file.
- 8 (change the provider after install, show it everywhere): `ostack-agent
  provider` runs the same flow interactively as the runtime user (same
  writer, same connection test, same warnings) and rewrites only the
  `agent:` section through `config_writer` (backup, atomic); `/model` in the
  TUI keeps switching models within the same provider (`agent.models`). The
  banner, `ostack-agent status` and doctor always show the active provider
  and model; doctor checks the key source (file present 0600 / env var set,
  never the value) and connectivity (one small request, fixed reasons) and is
  a WARN when the provider is unreachable. Acceptance: provider command tests
  with a fake server and a pty, doctor tests, status/banner tests.
- 9 (nodes step): all / per role (controller, compute) / manual choice from
  the inventory; the node step always runs `--check --diff` first and then
  asks y/N on a TTY; `--yes` and the answers file never skip that question
  (without a TTY the node apply is skipped with one line telling how to run
  it). Acceptance: tests that `--yes` does not apply, per-role selection.
- 10 (other options): Claude CLI install source when provider 1 is chosen
  (online / offline path / already installed), login now (`ostack-agent
  login` at the end) or later; extras `[tui]`/`[osc]`; `log_timezone`
  detected from a node and confirmed; package source online or wheelhouse.
  Acceptance: config written with these values.
- 11 (resume and idempotency): detect what is installed (runtime user,
  wrapper version, credential, provider and key source, config, ssh trust)
  and offer per step skip / redo / change; a second run with the same answers
  changes nothing.
- 12 (summary, log, doctor): a SUMMARY screen of every choice (user and its
  isolation status, credential source and detected role, LLM provider, model,
  key source and the data warning, nodes, extras, timezone, package source)
  then one confirmation before anything is applied; an install log file
  (mode 0600, no secrets, path shown at the end); at the end doctor runs and
  the next steps are shown. Acceptance: log scrub test, summary content test.
- 13 (README): the install section rewritten along the interactive flow, an
  example answers file (no secrets, with an `llm:` section), the
  existing-user warning, the credential and LLM choices (presets, key file vs
  env var, data warning, `ostack-agent provider`) explained; doc tests bound
  to the real flags.
- 14 (lab plan items): added to `prompts/lab-test-6.md` (written in M5.7 task
  18): interactive install with (a) a dedicated user and a new credential, and
  (b) an existing user with an existing clouds.yaml credential; doctor WARNs
  match the choices; `--dry-run` on the lab changes nothing; switch the
  provider with `ostack-agent provider` (Claude ↔ an OpenAI-compatible
  endpoint when one is available) and compare with `ostack-agent eval`.

## M5.7 — Linux node diagnostics (linux-admin skill) (operator request, 2026-12-14)
Goal: many incidents start in the Linux layer of a node (disk, inodes, memory,
OOM, time, links/bonds, failed units, read-only filesystems, SELinux), not in
an OpenStack service. The agent must check the OS health of controller,
compute and EDPM nodes read-only and use it in RCA. Design decisions:
DECISIONS 2026-12-14 "M5.7 Linux node diagnostics" and "M5.7 /var/log helper
and third-party services". Order: wrapper → client and CLI → installer →
skill → RCA integration → openai-compat → /var/log helper and third-party
services → lab plan.
Every task keeps the usual DoD; one task per loop iteration.

Common rules for every check (locked by tests):
- fixed argv per check (absolute binaries as readonly constants), no free
  input; the only arguments are a unit name (fixed allowlist or the validated
  pattern `tripleo_[a-z0-9_]+`, max 64 chars) and a time window from the
  fixed list `1h|6h|24h` (`oom`: `24h` only); anything else = exit 2,
  rejected before any command runs, in the wrapper AND in the client;
- output capped in the wrapper (lines and bytes per check, stated in the
  protocol comment), stderr discarded, NUL bytes stripped, `timeout -k 5 15`;
- on the client side every line goes through the normalize/redaction path
  (journal lines may hold passwords or tokens), output short for the LLM,
  `--json` optional;
- root only through `sudo -n` with ONE exact-argv rule per command in
  `/etc/sudoers.d/ostack-ro` (no wildcard, no `*`, validated `visudo -cf`);
  journal reads through the `systemd-journal` group, never sudo;
- process lists show `comm` only, never arguments (secrets in argv).

- 1 (wrapper, resource checks): protocol version 3 (`version` prints
  `ostack-node-wrapper 3`; v1/v2 requests unchanged). New `check` names:
  `loadavg` (`/proc/loadavg` + `nproc`), `memory` (`free -m`, a fixed subset
  of `/proc/meminfo`: MemTotal, MemAvailable, SwapTotal, SwapFree, Committed_AS,
  HugePages_Total, HugePages_Free), `top` (`ps -eo
  pid,user,%cpu,%mem,rss,comm --sort=-%cpu` first 15 rows), `df-inodes`
  (`df -iPl`), `mounts-ro` (read-only mounts from `/proc/self/mounts`,
  excluding a fixed list of pseudo filesystems), `file-nr`
  (`/proc/sys/fs/file-nr`), `vmstat` (`vmstat 1 3`), `sockets` (`ss -s`).
  Acceptance: argv per check asserted by tests (fake binaries record argv),
  caps tested, unknown check / extra argument = exit 2, `comm` only in `top`.
- 2 (wrapper, systemd): `failed-units` (`systemctl --failed --plain
  --no-legend --no-pager`), `unit <name>` (`systemctl show -p
  ActiveState,SubState,Result,NRestarts,ExecMainStatus,ActiveEnterTimestamp
  -- <name>.service`). Allowlist (RHEL 9 / RHOSP 17.1, verified in the lab
  plan, task 10): chronyd, sshd, openvswitch, ovs-vswitchd, ovsdb-server,
  NetworkManager, auditd, iscsid, multipathd, rsyslog, podman, pacemaker,
  corosync, pcsd, crond, systemd-journald, plus `tripleo_[a-z0-9_]+`.
  Acceptance: name validation tests (`../`, spaces, `;`, upper case, too long,
  a unit outside the list), argv tests.
- 3 (wrapper, journal): `journal-unit <name> [1h|6h|24h]` (`journalctl -u
  <name>.service --since -<w> -n 300 --no-pager -o short-iso`, default 1h),
  `kernel [1h|6h|24h]` (`journalctl -k -p warning --since -<w> -n 300
  --no-pager -o short-iso`), `oom [24h]` (kernel journal 24h filtered in the
  wrapper with a fixed pattern: `oom-kill|Out of memory|oom_reaper`),
  `hardware [24h]` (kernel journal 24h, fixed pattern `mce|EDAC|Machine
  Check|Hardware Error`). Runs as `ostack-ro` in group `systemd-journal`.
  Acceptance: window list enforced, the same name rules as `unit`, caps, a
  test journal line with `password=...` reaches the client redacted.
- 4 (wrapper, time and network, no root): `time` (`timedatectl show`,
  `chronyc -n tracking`, `chronyc -n sources`), `links` (`ip -br link`,
  `ip -br addr`), `link-stats` (`ip -s -s link`; errors/drops), `mtu` (name,
  state, mtu from `ip -o link`), `bonds` (`/proc/net/bonding/<bond>`, bond
  names from the directory listing validated `[a-zA-Z0-9_.-]{1,15}`, never from
  the caller), `routes` (`ip route`, `ip -6 route`), `resolv`
  (`/etc/resolv.conf`, comments dropped). Acceptance: argv/paths asserted,
  caps, a bond file name outside the pattern is skipped.
- 5 (wrapper + sudoers source, root checks): `ovs` (`sudo -n ovs-vsctl
  show`), `ovs-bonds` (`sudo -n ovs-appctl bond/show`), `selinux`
  (`getenforce`; `sudo -n ausearch -m AVC -ts recent -i`, cut to 100 lines).
  One single source for the sudoers rules (a file under `node-wrapper/`
  read by install.yml and by tests); a missing binary = one fixed line
  (`not available on this node`), exit 1.
  Acceptance: the exact sudoers lines are tested, no wildcard, `visudo -cf`
  passes in the test when available.
- 6 (client): `platform/rhosp.py` request builders and validation for every
  v3 check (same rules as the wrapper, single tuple of names per kind);
  version negotiation: a v3 check against a v1/v2 wrapper is refused with one
  fixed line naming the reinstall (`node wrapper protocol 2 is too old for
  this check; rerun node-wrapper install.yml`), v1/v2 requests keep working;
  output normalized and redacted per check; RHOSO EDPM nodes use the same
  wrapper. Acceptance: fixtures per check (fictitious, scrubbed), redaction
  tests, refusal message test.
- 7 (CLI): `ostack node <node> <check> [args]` for every check, `--json`;
  `ostack node --role controller|compute|edpm <check>` and `ostack node
  --all <check>`: at most 4 nodes in parallel, per-node timeout, one summary
  line per node then the details, a failing node never hides the others.
  Acceptance: CLI tests with a fake ssh runner, help text lists the checks,
  argument errors exit 2 with a fixed line.
- 8 (health): `ostack node health <node>` (also with `--role`/`--all`): one
  screen, one line per item with OK/WARN/CRIT and the evidence value. Pure
  parser + fixed thresholds (module constants locked by tests): disk and
  inode use ≥90% CRIT, ≥80% WARN; load1 > 2×nproc WARN; swap used > 50% WARN;
  any OOM kill in 24h CRIT; chrony offset > 100 ms WARN, > 1 s CRIT, not
  synchronised CRIT; failed unit WARN, CRIT when it is an OpenStack/OVS unit
  (`tripleo_*`, openvswitch, ovs-vswitchd, ovsdb-server, pacemaker, corosync);
  link or bond slave down CRIT; read-only filesystem CRIT; new AVC denial
  WARN; a check that cannot run = UNKNOWN (never OK). Acceptance: fictitious
  fixtures for OK/WARN/CRIT/UNKNOWN per item, boundary values (exactly 80%,
  90%, 100 ms, 1 s) tested.
- 9 (installer): `install.yml` installs wrapper v3, the sudoers file on every
  node role that needs it (controller, compute, EDPM; exact rules from task 5,
  `validate: visudo -cf`), `ostack-ro` in group `systemd-journal`;
  idempotent (second run 0 changed); `uninstall.yml` removes the group
  membership and the new rules; `INSTALL.md` updated (check/diff first,
  serial 1, `sshd -t`). A sync test: the check names in the wrapper = in
  `platform/rhosp.py` = in the CLI help = in the skill = the sudoers rules.
- 10 (skill): `.claude/skills/linux-admin/SKILL.md` (≤150 lines) +
  `references/rhel9.md`: flow symptom → relevant checks → thresholds →
  conclusion that quotes output lines (the evidence rules of openstack-rca);
  symptom map: VM slow/hung → loadavg, memory, top, oom, vmstat; boot fails
  on a compute → df, df-inodes, oom, journal-unit tripleo_nova_libvirt (or
  the 17.1 virtqemud unit), kernel; network/VIF timeout → links, link-stats,
  bonds, ovs, mtu, journal-unit ovs-vswitchd; DB/RabbitMQ timeout → time,
  df, memory on controllers; random API errors → time skew, file-nr,
  sockets; storage → mounts-ro, kernel, iscsid/multipathd. `rhel9.md`: where
  each output comes from, what it means, controller vs compute vs EDPM
  differences. Only recommendations for the operator; never runs a fix,
  never suggests more credentials or access. Acceptance: skill lint test
  (every command in the skill is a valid `ostack` command and check), size
  limit test.
- 11 (RCA integration): openstack-rca gets an "OS layer" step: run `ostack
  node health` on the nodes involved (instance host, controllers that served
  the request) before concluding a root cause in OpenStack;
  check-control-plane suggests `ostack node health --role controller` when
  DEGRADED; the persona/system prompt mentions Linux node diagnostics.
  Acceptance: skill text tests, prompt test, an eval fixture scenario where
  the root cause is a full disk on the compute.
- 12 (openai-compat): `agent/tools.py` allowlist accepts the `node`
  subcommand with the new checks and `health` (same validation as the CLI);
  forbidden forms refused. Acceptance: tool tests.
- 13 (root log helper): `/usr/local/libexec/ostack-ro-readlog` (root:root
  0755, installed by install.yml), called by the wrapper through ONE sudoers
  rule `ostack-ro ALL=(root) NOPASSWD: /usr/local/libexec/ostack-ro-readlog`
  (no other root path for logs). The rule allows any arguments, so the helper
  is the security boundary and validates everything itself: `#!/bin/bash -p`,
  no `eval`, fixed `PATH`, `LC_ALL=C.UTF-8`, absolute binaries, arguments
  only as plain words. Modes: `tail <alias> [N]` (N 1–2000), `grep <alias>
  <word>` (`grep -F -i -m 2000 -- <word>`, word `^[A-Za-z0-9._:@/-]{3,64}$`),
  `grep-req` stays the OpenStack log path of the wrapper. Files: regular file
  only, never a symlink (`lstat` check; the file and every parent directory up
  to `/var/log` or `/var/opt` must be root-owned and not writable by group or
  others, so an unprivileged user cannot swap it between check and read),
  plus one plain rotation `<file>.1`; output capped (lines and bytes).
  Built-in aliases (RHEL 9): `messages`, `secure`, `cron`, `boot`, `dnf`
  (`/var/log/dnf.log`), `audit` (`/var/log/audit/audit.log`). `secure` and
  `audit` hold authentication data: read-only, always redacted on the client,
  stated in README. Acceptance: helper tests reject an unknown alias, a word
  outside the pattern, control characters, a symlink, a file in a group- or
  world-writable directory, extra arguments; argv of tail/grep asserted.
- 14 (operator list `/etc/ostack-ro/extra.conf`): root:root 0644, written by
  install.yml from the Ansible variables `ostack_extra_units` and
  `ostack_extra_logs`; format, one entry per line: `unit <unit-name>` and
  `log <alias> <absolute path>`. Read only by the wrapper/helper (never input
  from the agent). Validation: unit `^[A-Za-z0-9@._-]{1,64}$`, alias
  `^[a-z0-9_-]{1,32}$` (must not shadow a built-in alias), path absolute under
  `/var/log/` or `/var/opt/`, no `..`, not a symlink, the parent rules of task
  13. One bad line rejects the whole file with one clear fixed line (nothing
  from the file is used). Units in the list are accepted by `unit` and
  `journal-unit`; logs by the helper's `tail`/`grep`. README/INSTALL.md show a
  security-agent example with PLACEHOLDER values only (never guessed names):
  `ostack_extra_units: [<Trend Micro agent unit>]`, `ostack_extra_logs:
  [{alias: trendmicro, path: <agent log path>}]`. Acceptance: parser tests for
  valid, broken and dangerous files (symlink path, `..`, `/etc/shadow`,
  duplicate or shadowing alias, overlong names, control characters).
- 15 (discovery, no root): `check units-running` (`systemctl list-units
  --type=service --state=running --plain --no-legend --no-pager`, capped) to
  see non-OpenStack services (security agents, backup, monitoring);
  `check rpm-recent` (`rpm -qa --last`, first 30 lines) for recent package
  changes as candidate causes; `ostack node <node> extra` shows the active
  extra.conf: aliases and unit names only, never the paths; a rejected file
  shows only the fixed rejection line. Acceptance: argv tests, caps, a test
  that no path from extra.conf is printed.
- 16 (CLI and client): `ostack node <node> log <alias> [--tail N | --grep
  WORD]`; `unit <name>` and `journal-unit <name>` accept the built-in
  allowlist plus the node's extra.conf (the wrapper decides; the client
  validates the name pattern only and shows the wrapper's refusal). Every line
  normalized and redacted (fictitious `secure`/`audit` lines with passwords,
  tokens and keys in tests). openai-compat tool allowlist and the sync test
  (built-in aliases: helper = CLI help = skill = INSTALL.md) are extended.
- 17 (skill, third-party agents): linux-admin gets a section "third-party
  agents (AV/EDR/backup/monitoring)": symptom → checks: high CPU/IO or slow
  VMs → `top` (agent `comm`), `vmstat`, `journal-unit <agent>`;
  connection/port failures or VIF timeout → `journal-unit` + the agent log
  (firewall/IPS module), `kernel`; OpenStack processes dying suddenly →
  `kernel`/`oom` + the agent log (quarantine/kill); file/disk errors → the
  agent log (scan locks), `mounts-ro`. Time correlation: compare agent event
  timestamps with the RCA timeline (UTC, `log_timezone`). An agent not in
  extra.conf: name it from `units-running` and suggest the operator adds it;
  never conclude without log evidence. Only recommendations for the operator
  (e.g. exclusions for `/var/lib/nova`, `/var/lib/libvirt`, `/var/lib/mysql`,
  disk images); never changes the agent's configuration.
- 18 (lab plan, docs only): `prompts/lab-test-6.md` (also holds the M5.6
  interactive installer cases, M5.6 task 14): every check on the 5
  nodes (binary/path present on RHEL 9 / 17.1, `systemd-journal` group works,
  sudoers rules and the log helper work), safe scenarios with the operator's
  approval: fill a test file on one compute disk to ≥80% → health WARN and RCA
  names the disk, then delete the file; stop chronyd for a short time on one
  compute → health time WARN/CRIT, then start it again; everything restored
  and checked. Third-party agent (Trend Micro XDR in the lab): `check
  units-running` on the 5 nodes to find the real unit name and log path,
  fill extra.conf through install.yml (check/diff first), read the agent's
  log and journal, then ask the agent "apakah ada service non-OpenStack yang
  mungkin mengganggu compute-0?" and score the answer against the evidence.

## M5.8 — lab fixes round 5 (from RHOSP 17.1 lab test 5, 2026-12-14)
Report: `docs/lab-tests/2026-12-14-rhosp17.1-round5.md` (section 9). Already done
during the round (operator request): R5-1b/R5-1c (login = `claude auth login`),
R5-4..R5-7 (Claude Code style TUI, full screen with wheel scroll and drag-to-copy).
Not started; it comes after M5.6 (interactive installer) and M5.7 (Linux
node diagnostics); renumbered twice on 2026-12-14 by operator decision (first
M5.6, then M5.7, now M5.8). Suggested order: R5-1, R5-9 (its stdout log
entries can reuse the log helper of M5.7 task 13), then the Low items.
- R5-1 (Medium): `create-reader-credential.sh --role admin` (dedicated user): the
  first application credential create fails with Keystone 401 right after the
  role grant and password reset (likely a revocation event with one-second
  resolution); the role is already granted but no credential exists, and the
  same command succeeds a few seconds later. Acceptance: the create waits and
  retries a bounded number of times (e.g. 3 x 2 s) on 401 right after the grant
  or reset, or authenticates after the next second; a failure still prints the
  one fixed line and leaves no half-created credential; tests with a fake
  `openstack` that answers 401 once.
- R5-9 (Medium): container stdout logs are not reachable: `ostack logs` has no
  service for `/var/log/containers/stdouts/` (rabbitmq, haproxy, galera/mysql,
  ovn_controller, nova_libvirt). Acceptance: wrapper protocol entries for a
  fixed allowlist of stdout log files (no globbing of arbitrary names), the
  podman k8s-file / json format parsed into the normalized line, redaction
  tests, `cp-health`-related skills point to them; installed through
  `install.yml` with the usual check/diff.
- R5-2 (Low): `ostack-agent status` shows no credential role (R4-e5 said
  "banner/status"). Either show the role class from a cached doctor/probe
  result without a network call, or change the docs to say status never
  shows it.
- R5-3 (Low): doctor `credential-expiry` says "reader credential" for an admin
  credential; use a neutral word ("credential") or the role class.
- R5-7a (Low): full-screen drag selection: a drag released outside the chat
  pane (input box, status bar) is never copied and its highlight stays until
  the next click; a tool block toggle with the same row count or a terminal
  resize can leave the highlight over other text (copy is always from the
  current render). End the drag from any window's mouse release; clear the
  selection when the rows under it change.
- R5-8 (Low): the full-screen banner/status shows `model: -` before the first
  turn while the line chat shows `chosen by the Claude CLI` for claude-code
  without `agent.model`; use the same text.
- R5-10 (Low): rsa/ecdsa host keys added by `UpdateHostKeys` in round 4 stay in
  `known_hosts` (the writer only adds). Document a cleanup step or let the
  ssh trust writer offer to remove non-ed25519 keys of managed nodes.
- R5-11 (Low): `ostack-agent audit` text view does not show `sudo_user` (JSON
  does); show it when set.
- R5-12 (Info, optional): `ostack os` API error lines show the full endpoint
  URL; consider showing only the service and status.
- R5-13 (Low): `ostack os resource provider trait list` text output is cut
  (`... N more`); the trait list is short and needed whole for RCA (raise the
  cap for this pair or never cut it).

## M6 — Upstream kolla-ansible adapter
- platform/kolla.py, /var/log/kolla, sudoers whitelist doc, references/kolla.md

## M7 — Headless alert RCA
- `runner/alert-rca.sh`: Alertmanager webhook payload → `claude -p` with openstack-rca skill
  → markdown report saved to reports/; runs in sandbox with reader creds only

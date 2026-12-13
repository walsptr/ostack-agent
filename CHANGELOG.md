# Changelog

All notable changes to `ostack-agent` are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). `ostack-agent --version` prints
the package version and, when the build wrote `src/ostack_agent/BUILD_COMMIT`,
the commit it was built from.

## [Unreleased]

### Added
- `ostack os endpoint list` and `ostack os catalog list` (list only) to map
  an API VIP, such as a stopped pacemaker `ip-<address>` in `cp-health`, to
  its services. The text of `catalog list` shows one row per service with
  its endpoints as `interface=url` pairs; `--json` keeps every field.
  `URL`/`Endpoints` cells of `ostack os` text are cut at 300 characters
  instead of 60. `endpoint show`, `catalog show`, `service` and `region`
  stay refused. The openstack-rca RHOSP reference, check-control-plane and
  openstack-info skills point to them for a stopped VIP.
- Full-screen chat (both providers): `/copy [FILE.md]` copies the last
  finished answer (its redacted display lines, never a partial answer).
  `/copy` sends it to the terminal clipboard as an OSC 52 sequence (base64,
  at most 64 KiB; support cannot be detected, so it is always sent and the
  note names `/copy FILE.md` as the fallback); `/copy FILE.md` writes it to
  a new file with the rules of `/export` (`.md`, never overwritten, no
  symlink, mode 0600, path never shown). `/help` and the slash hint list
  it; the line-based chat is unchanged.
- Full-screen chat (both providers): F2 turns a selection mode on or off.
  While it is on the mouse capture is off, so the terminal can select and
  copy text with a plain drag, and the status bar starts with
  `selection mode (F2: back to mouse scroll)`; the keyboard keys (scroll,
  Enter, Esc/Ctrl-C, Ctrl-D, Ctrl-T, Tab, history) work as before and a
  running turn is never cancelled. The chat opens with the mode off
  (mouse wheel scroll as before). The banner tips line now names F2 and
  Shift+drag: `/help, Esc or Ctrl-C cancels, Ctrl-D twice exits, F2 or
  Shift+drag selects text`.
- `setup_token` parser: any visible character after a cursor-move or erase
  escape inside a token or URL now refuses the value (not wired to `login`
  yet). Before, only a token or URL character after the escape did, so
  `sk-ant-...<ESC[K> │ ...rest ok` (a frame character, a non-ASCII
  letter or ASCII punctuation after the escape) still gave the cut first
  part. Accepted cost: a whole value followed on the same line by an escape
  and then any visible character (`sk-ant-...<ESC[K>│`) is refused too
  (`--manual`); an escape followed by a real line break still keeps it.
- `setup_token` parser: a cursor-move or erase escape inside a token or URL
  never cuts it (not wired to `login` yet). When the last visible character
  before such a line break and the first one after it are both token or URL
  characters (spaces around it ignored, no real line break in between), the
  cleaned output gets a fixed mark (U+FFFD) before the break, so
  `sk-ant-...<ESC[K>...rest ok` is refused instead of giving the cut first
  part. Accepted cost: a value followed on the same line by an escape and
  then a word (`sk-ant-... <ESC[K>Done.`) is refused too (`--manual`).
- `setup_token` parser: cursor-move and erase escapes are line breaks (not
  wired to `login` yet). In the cleaned output every escape but SGR (colour)
  and the control strings (OSC, DCS, SOS, PM, APC) is now one line break:
  CSI such as `ESC[K`, `ESC[1A`, `ESC[G`, `ESC[H`, the two-character
  escapes (`ESC E`, `ESC D`, `ESC M`, `ESC 7`, `ESC 8`), `ESC ( B`, the
  8-bit CSI, BS and the other C1 controls. Before, `sk-ant-...<ESC E>Done.`
  gave a wrong, joined token. Blank lines next to such a break are merged,
  so a value split by an Ink redraw is refused, never cut short. A token
  must now end at a clear end (ASCII whitespace or punctuation, a frame
  character, a visible space, or the end of the text, also after zero-width
  characters); a token followed by any other character (U+200C, a soft
  hyphen, a letter such as `é`, a control character) is refused, never cut.
- `setup_token` parser: separators and zero-width characters (not wired to
  `login` yet). In the cleaned output a TAB is now a space and VT, FF, NEL
  (U+0085), U+2028 and U+2029 are line breaks, so a token is never joined
  with the word printed after it (before, `sk-ant-...<VT>Done.` gave a
  wrong, joined token). Zero-width characters (U+200B, U+2060, U+FEFF) count
  as gap characters; a token split by them on one line is refused. A login
  URL that looks wrapped is refused even when a non-delimiter character
  (NBSP, a box-drawing line) comes right after it, so another URL never wins
  in its place.
- `setup_token` parser: more frame characters (not wired to `login` yet).
  A token or login URL wrapped inside an ASCII box (`| ... |`, `+----+`
  borders), block elements (U+2580-U+259F) or arrows (U+2190-U+21FF), or
  followed by a Unicode space (NBSP, U+2000-U+200A, U+3000, ...) before the
  line end, or continued on a line that starts with one, is now refused,
  never cut short. A whole value in a one-line ASCII box followed by a
  `+----+` border is refused too (login will fall back to `--manual`);
  nothing refused before is accepted now. A wrapped login URL now makes
  the whole result empty even when another valid URL is printed.
- `setup_token` parser hardening (not wired to `login` yet): a token or
  login URL that looks wrapped onto the next line is refused, never cut
  short or joined, also when the next line is indented (spaces or tabs) or
  the value is drawn inside a box (box-drawing characters U+2500-U+257F
  around it). A whole value inside a one-line box, followed by an empty
  line, a closing box line or a sentence with spaces is still found; a
  one-word line right after the value (for example `Done.`) is refused too,
  so login will fall back to `--manual`. The check stays linear in the size
  of the output.
- `setup_token_runner` process lifecycle (not wired to `login` yet): the
  whole process group of `claude setup-token` is stopped (SIGTERM, then
  SIGKILL) before the program is reaped, also when it already exited on its
  own, so a helper process it left behind does not survive the run; the
  wait for its exit status after the end of output is bounded by the time
  left before the deadline (`timeout` past it).
- `ostack-agent login --manual`: the existing paste flow (prompt, messages
  and exit codes unchanged; plain `login` still uses it). `--manual` given
  twice or next to any other argument exits 2 with the fixed line, never
  echoing the argument.
- Internal module `setup_token` (pure, no I/O): finds the login URL and the
  token in captured `claude setup-token` output after stripping terminal
  escapes; fails closed (no result) on oversized, ambiguous or unexpected
  output. Not wired to `login` yet.
- Internal module `setup_token_runner`: runs `claude setup-token` on a
  pseudo terminal of its own, hands the login URL to the caller, writes the
  pasted code to the program and returns the token only to the caller
  (fixed outcomes: ok, no URL, no token, invalid code, timeout, cancelled,
  failed, too much output). Nothing is printed, logged or written; the
  program is always stopped and reaped. Not wired to `login` yet.
- `setup_token` / `setup_token_runner` hardening (not wired to `login`
  yet): a token that looks wrapped onto the next line, or a login URL
  directly followed by a non-ASCII or other non-delimiter character, is
  refused instead of returned cut short; a token is only accepted when it
  is printed after the code was written (and is the one token of the whole
  output); a code containing `sk-ant-` is refused before anything is
  written; the output is parsed again only when new bytes arrived.
- Full-screen chat (both providers): while the input is a `/` word, one
  grey hint line between the status bar and the input lists the matching
  slash commands (`/` all of them, `/e` -> `/export /exit`) followed by
  `(Tab completes)`, or `no matching command; /help lists commands`. It is
  built from fixed text only (the typed input is never echoed), cut to the
  screen width, follows `NO_COLOR`, and disappears on a space, an empty
  input, Enter or a plain question. Tab, the line chat, `ask` and `eval`
  are unchanged.

### Changed
- Node wrapper `tail <service> [N]`: when the current log file has fewer
  than N lines (a quiet log rotated daily is often empty right after the
  rotation), the missing lines come from the end of the plain rotation
  `<file>.1` first (chronological, unchanged lines, a missing final newline
  added), never more than N lines in total. A current file with N lines or
  more never reads `<file>.1` (output unchanged). A `<file>.1` that is a
  symlink, not a regular file or unreadable is ignored; `.gz` and older
  rotations are never read. Protocol version stays `2`; reinstall the
  wrapper (or run the playbook again) on every node so
  `ostack logs <service> --since 3d` finds lines of a just-rotated log.
- `runtime/setup-runtime-user.sh` rerun on an existing `~/venv` prints the
  `to add the extras` pip hint only when the `[osc,tui]` extras are not all
  installed. A fixed read-only check runs as `ostack-agent`
  (`<venv>/bin/python -I -c` with stdlib `importlib.metadata`, presence of
  each distribution only, no version check, no import, no network, no
  write); when it passes the script prints `extras [osc,tui] already
  installed`, and any failure prints the old hint unchanged. The venv is
  still never modified.
- ssh to the nodes no longer lets OpenSSH update `known_hosts`: the managed
  `~/.ssh/config` block of `ssh_writer` has `UpdateHostKeys no` in every
  `Host` entry, and the adapter `SSH_OPTIONS` (every wrapper request, the
  `doctor` `version` check) and `ostack_ssh_options` of the node installer
  end with `-o UpdateHostKeys=no`. After the first connection
  `known_hosts` used to gain the nodes' rsa/ecdsa keys and a
  `known_hosts.old`; it now stays exactly the verified ed25519 keys. A
  block written by an older version is replaced once (the first rerun of
  `write-agent-ssh-trust.sh` shows `managed block replaced` and asks for
  confirmation); keys or `known_hosts.old` already written are not removed.
- `runtime/remove-runtime-user.sh` also removes the Claude CLI temporary
  directories `/tmp/claude-<uid>` and `/tmp/cc-socks` of the removed user,
  so a new `ostack-agent` with the same uid does not inherit them. Only
  these two fixed paths, only when the user exists, only a directory (not
  a symlink) owned by its uid, checked before the prompt and again right
  before `rm -rf --one-file-system`, after `userdel` succeeded and before
  `/var/lib/ostack-agent`; anything else is never removed and is named as
  `not removed (not owned by ostack-agent / not a directory): <path>` in
  the summary. `--help` and README name them.
- Line-based chat (both providers): the tips `/help for commands, /exit to
  leave` are shown once, as the last banner line; the second ready line
  `ostack-agent: type /help for commands, /exit to leave` is gone. A
  `claude-code` chat without `agent.model` shows
  `model: chosen by the Claude CLI` in the banner status line (as
  `ostack-agent status`) instead of `model: -`. After a turn in which the
  model reported by `claude` is first known or changes, one line
  `model: <model>` (redacted, paths aliased) goes to stderr; the same model
  again writes nothing. The claude-code spinner now stops before the
  answer is printed (as in the `openai-compat` chat). In the claude-code
  line chat, after a model change, `/model`, `/export` and later audit
  `question` records carry the latest reported model. The full-screen chat,
  `ask` and `eval` are unchanged.
- `ostack-agent login` logs in in one step on a terminal: with stdin and
  stderr on a terminal and no argument it runs `claude setup-token` itself
  on a pty (the `claude` of the chat preflight, `~/.local/bin/claude` below
  the passwd home first, OpenStack secret variables removed from its
  environment), shows one fixed line and the login URL, reads the
  authorization code without echo and stores the token it prints (never
  shown), within 10 minutes. Every failure (invalid code, timeout, no URL,
  no token, `claude` failed, too much output, `claude` not found) is one
  fixed line naming `ostack-agent login --manual`, exit 1; Ctrl-C is
  `ostack-agent: login: cancelled`. `ostack-agent login --manual` is the old
  paste flow; a stdin that is not a terminal is still read as one token
  line without `--manual`. The `claude` lookup of the preflight is now the
  shared `launcher.find_claude` (no behaviour change).
- Launcher preflight (`ostack chat`/`ask`, `ostack-agent` claude-code
  chat and `ask`): `~/.claude/settings.json` holding only the keys the
  Claude CLI writes itself, `autoUpdatesChannel` (exactly `"stable"` or
  `"latest"`) and `spinnerTipsEnabled` (a JSON boolean), next to the
  already accepted `$schema`, `theme` and `permissions`, no longer gives the
  user settings warning. The check stays an allowlist: any other value of
  these keys, a repeated key, or any other key (`model`, `env`, `hooks`,
  `outputStyle`, unknown keys, ...) still gives the same warning, which
  never shows the file content.
- `check-control-plane` skill and the RHOSP RCA reference: a `leftover`
  container line is a normal pacemaker bundle artifact and never decides
  the verdict when its bundle is healthy or an optional bundle is not
  configured; it is never named as the cause of DEGRADED when another
  problem line (for example `stopped:`) is shown, and the agent never
  suggests cleaning up, removing or restarting leftover containers. The
  answer quotes the lines that decide the verdict before any informational
  line. Verdict logic and CLI output are unchanged.
- Rerunning `runtime/write-agent-ssh-trust.sh` (and so step 5 of
  `runtime/install.sh`) with the node host keys and the managed
  `~/.ssh/config` block already in place no longer shows a preview or asks
  `Write this to ...? [y/N]`: a new read-only `ssh_writer check` builds the
  same plan as `preview`/`write` and prints `unchanged` or `differs`; on
  `unchanged` the script prints `ssh trust: ~ostack-agent/.ssh/known_hosts
  and ~ostack-agent/.ssh/config already up to date; nothing written` and
  exits 0 without reading stdin, so `install.sh` goes on to the doctor. A
  conflict now stops at the check (exit 1, conflict lines on stderr,
  nothing written); any other answer fails closed.
- Rerunning `runtime/install.sh` with the node wrapper already installed
  no longer asks "Apply node-wrapper/install.yml to these nodes?": when
  the `--check --diff` run of every group exits 0 and its `PLAY RECAP`
  shows only host lines with `changed=0`, step 3 prints `node wrapper:
  --check reported changed=0 on every host; nothing to apply` after the
  check summary and goes on to step 4 without the real run or the second
  run. A group without a `PLAY RECAP`, any other line after it, or any
  host with changes keeps the old y/N, real run and idempotency check.
- Rerunning `runtime/write-agent-config.sh` (and so step 5 of
  `runtime/install.sh`) with an identical `config.yaml` no longer fails:
  a new read-only `config_writer check` compares the rendered bytes with
  the existing file first, and an identical file prints
  `... config.yaml unchanged; nothing to write` and exits 0 without a
  preview or a y/N prompt, so the ssh trust and the doctor still run. A
  file with other content and no `--force` now stops before the preview
  with a line that asks for `--force`. `config_writer write` with
  identical bytes reports `unchanged` (exit 0, no backup, not rewritten)
  instead of "already exists".
- `ostack-agent doctor` `provider-cli` now counts the token stored by
  `ostack-agent login` as a login: a stored token is `PASS` ("logged in
  with 'ostack-agent login'") even without `~/.claude/.credentials.json`,
  an unusable token file is `FAIL` (run `ostack-agent logout` and
  `ostack-agent login`), matching `ostack-agent status` and chat/ask. The
  "not logged in" `WARN` now suggests `ostack-agent login`. The token is
  never shown; the `openai-compat` provider does not look at it.

### Added
- The `[osc]` extra now also installs the python-openstackclient plugins
  `osc-placement`, `python-octaviaclient` and `python-heatclient`, so the
  allowed placement (`resource provider ...`, `trait list`), load balancer
  (`loadbalancer ...`) and Heat (`stack ...`) reads of `ostack os` run
  in-process behind the read-only HTTP guard (their clients use the guarded
  session). The default runtime setup and `make wheelhouse` pick them up
  through the extra; rebuild an offline bundle to include them. A plugin
  probe that fails now also gives the fixed `openstack plugin not
  installed: <package>` line.
- `ostack os` (in-process path) refuses a placement (`resource provider
  ...`, `trait list`), load balancer (`loadbalancer ...`) or orchestration
  (`stack ...`) command whose python-openstackclient plugin is not
  installed with one fixed line `openstack plugin not installed:
  <package>` (`osc-placement`, `python-octaviaclient`,
  `python-heatclient`), exit 1, before the client starts. Detection reads
  only the `openstack.cli.extension` entry points of the installed
  metadata (no plugin is imported; any error counts as not installed).
  Before, these commands failed with `openstack failed (exit 2)`. The
  `openstack_cli` path is unchanged.
- The audit log records the role class of the cloud credential per chat
  session: every `question` record has a new last field `credential`
  (`admin`, `member`, `reader`, `unknown` or `null`), taken from the same
  one probe per chat that makes the banner `credential:` line (line and
  full-screen chat, both providers). Any other value is written as `null`;
  `ask` (which never probes) always writes `null`. `ostack-agent audit`
  shows it as `credential=<class>` (`credential=-` when null) and `--json`
  always has the key; question records written before this change are
  still read (with `credential` `null`), a `credential` outside the
  classes or on a `tool` record is counted as malformed.
- `runtime/sudoers-ostack-agent-operators.example`: example sudoers rules
  (installed by no script) that let a placeholder group `%ostack-operators`
  run only `/home/ostack-agent/venv/bin/ostack-agent` as `(ostack-agent)`
  with an explicit argument list (none, `chat`, `ask *`, `status`,
  `doctor`, `doctor --json`, `audit`, `audit *`, `--version`; no `login` or
  `logout`, no `NOPASSWD`, no `SETENV`). The new README subsection
  "Operator access without a shell as `ostack-agent`" explains how to check
  and install it, how operators run the agent with `sudo -u ostack-agent`
  and the limits: anyone with root (including `stack` on a TripleO
  director) can still become `ostack-agent`, `/export` writes as
  `ostack-agent`, and the audit log keeps the real operator (login uid).
- The full-screen chat banner of `ostack-agent` (`openai-compat` and
  `claude-code`) shows the same `credential:` line right after the status
  line, from one probe per chat made after the setup succeeded and before
  the screen opens (a failed setup runs no probe). The line is only in the
  banner (not the status bar, `/export` or the audit log); Ctrl-C while the
  probe runs exits 130 and the `claude-code` session is still closed.
- The line-based chat banner of `ostack-agent` (`openai-compat` and
  `claude-code`) shows one `credential:` line right after the status line:
  `credential: admin (read-only enforced by ostack-agent)`,
  `credential: reader|member|unknown`, or
  `credential: unknown (run 'ostack-agent doctor')` when the class cannot be
  read. The class comes from one child `<venv bin>/ostack info credential
  --json` per chat (the `doctor` child, same environment, 8-second timeout);
  nothing of its output is shown and the chat always goes on. `ask`, `eval`,
  `status`, `doctor`, `login`, `logout` and `audit` do not run it.
- `ostack info credential` shows `role` (the class of the token's role
  names: `admin`, `member` (also `_member_`), `reader` or `unknown`; a raw
  role name is never shown, no extra API call) and `access_rules` (only the
  number of rules: `0` without rules, `-`/`null` when Keystone's value is
  not a list; no path, method or service). `--json` adds both keys after
  `expires_in_seconds`; the earlier fields are unchanged.
- `ostack-agent doctor` check `credential-role` (right after
  `credential-expiry`, from the same single `ostack info credential --json`
  child): `reader` is `PASS`; `admin` is always a `WARN` ("admin (read-only
  enforced by ostack-agent)", with or without access rules); `member`,
  `unknown` and unreadable output are a `WARN`. Skipped without a process
  unless `cloud-auth` passed; the exit code is unchanged (WARN only).
- `ostack os ... list` is bounded: a list result over 500 items is cut to
  500 on both paths (in-process and `openstack_cli`); `--json` then prints
  `{"items": [...], "truncated": true, "limit": 500}` (500 or fewer stay a
  plain JSON array) and the text adds the fixed line `... more items not
  read (limit 500); narrow the query (--limit, --marker, filters) or show
  one by ID or name`. `server list`, `flavor list`, `image list`,
  `volume list`, `volume snapshot list` and `volume backup list` get
  `--limit 501` appended when the user gives no limit (server-side, best
  effort). A user `--limit` (or an abbreviation down to `--li`) must be
  1..500 and given once; anything else is refused with the fixed line
  `--limit must be between 1 and 500` (exit 1, nothing run, value not
  echoed). `ostack os --help` describes `--limit`, `--marker` paging and
  `--all-projects`.
- `ostack info server|volume|port --all-projects` (flag, off by default):
  lists every project (openstacksdk `all_projects=True`; ports without a
  project filter) and adds a `project_id` column to the text and `--json`
  rows. It needs a credential whose policy allows it (a reader usually gets
  the fixed 403 line). `--all-projects` with an ID or with another resource
  is refused with a fixed line (exit 1, no API call, input not echoed).
  The agent tool `ostack(argv)` accepts the option without an allowlist
  change; the `openstack-info` skill mentions it.
- Read limit for the `ostack info server|volume|port` lists (with or without
  `--all-projects`): at most 500 items are read from the SDK list generator
  (one more is pulled only to detect the cut). A cut list ends with the
  fixed text line `... more items not read (limit 500); narrow the query or
  show one by ID or name`, and `--json` becomes
  `{"servers"|"volumes"|"ports": [...], "truncated": true, "limit": 500}`;
  a list that was not cut keeps the plain JSON array.

- `runtime/create-reader-credential.sh --role admin --accept-admin-risk
  --dedicated-user PROJECT`: the dedicated Keystone user `ostack-agent` gets
  role `admin` on `PROJECT` (granted when missing) and the credential is
  created with role `admin`, never unrestricted, description
  `ostack-agent admin (read-only enforced by ostack-agent)`. `--role admin`
  without `--accept-admin-risk` or `--dedicated-user`, `--accept-admin-risk`
  without `--role admin`, a repeated or invalid `--role`, or `--role` /
  `--accept-admin-risk` with `--revoke` is a usage error (exit 2, fixed
  message, before any command runs). Expiry for admin: 1 to 7 days, default
  1. A user is reused for admin only with direct `reader` and/or `admin` on
  `PROJECT` (no other role or scope, no group). A fixed three-line
  `WARNING:` goes to stderr before the create; on success a fourth line
  `role: admin` follows. Credential and cloud names are unchanged; the
  reader mode (default, also `--role reader`) behaves as before. `--revoke`
  never removes the admin role assignment (README gives the manual command).
- `ostack-agent doctor` check `locale` (last, after `extras`): runs
  `/usr/bin/locale charmap` with the minimal child environment plus
  `LC_ALL=C.UTF-8` and needs exit 0 and exactly `UTF-8`. Otherwise a
  `WARN` (`the C.UTF-8 locale is not available; the install scripts need
  it for Ansible: install glibc-minimal-langpack or glibc-langpack-en`, or
  "cannot tell" when `locale` cannot run or times out); never a `FAIL`.
  The output is never shown; `doctor` does not change its own locale.
- `ostack-agent doctor` check `credential-expiry` (right after
  `cloud-auth`, only when it passes): runs `ostack info credential --json`
  as a child process with the `cloud-auth` environment and timeout and
  reads only `expires_in_seconds`. `PASS` with at least 24 hours left,
  `WARN` below that, for a credential that never expires, an unknown
  expiry or an unreadable one (non-zero exit, timeout, invalid output),
  `FAIL` once expired. Only the remaining time is shown, never the id,
  name or date.
- `ostack info credential [--json]`: id, name, `expires_at` (ISO8601 UTC,
  `never` or `unknown`) and `expires_in` (`3d 4h`, `expired`, ...) of the
  application credential the configured `cloud` uses, read with one
  `GET /v3/users/{user_id}/application_credentials/{id}` from the IDs in the
  connection's token; `--json` adds `expires_in_seconds`. Takes no ID; the
  secret, roles, access rules and other fields are never shown.
  `access-rules.example.yaml` gains `identity GET
  /v3/users/*/application_credentials/*` for it; credentials created with
  the older rules must be rotated to use it where Keystone enforces them.
- `ostack-agent --version` shows the build commit
  (`ostack-agent X.Y.Z (commit <hash>)`) when the git-ignored package-data
  file `BUILD_COMMIT` holds a valid hash; without it the output is unchanged.
- `runtime/setup-runtime-user.sh` (first run and `--upgrade`) writes
  `BUILD_COMMIT` into the new deploy copy before pip, with the commit read
  from the checkout's `.git` files without running `git`; it prints
  `build commit: <hash>` or `build commit: unknown (...)` (not an error).
  A `BUILD_COMMIT` file in the checkout is never deployed.
- `make wheelhouse` (`runtime/build-wheelhouse.sh [--output DIR]`) builds an
  offline bundle of the dependency wheels (extras `osc` and `tui`, plus
  `setuptools` and `wheel`) for CPython 3.9 on x86_64 RHEL 9, with
  `SHA256SUMS`; never as root, never into an existing directory.
- `runtime/setup-runtime-user.sh --wheelhouse DIR` (first run and `--upgrade`)
  installs the Python packages offline from a `make wheelhouse` bundle: the
  bundle is validated, copied to a temporary directory of `ostack-agent`,
  verified with `sha256sum -c --strict` and given to every pip as
  `--no-index --find-links`; the copy is always removed.
- `runtime/install.sh --wheelhouse DIR` passes the bundle on to
  `setup-runtime-user.sh` in step 1 (after `--claude-binary` /
  `--claude-version`); only an absolute path is checked there.
- This changelog.
- Log lines in the libvirt daemon format (`virtqemud`/`libvirtd`) and the
  OVS/OVN vlog format (`ovn-controller`, `ovs-vswitchd`) are parsed into the
  normalized `timestamp | node | service | level | message` line (UTC
  timestamp, level, redacted message); oslo.log lines are parsed as before.
- `ostack logs` (RHOSP) and the node wrapper serve three more services:
  `libvirt` (`libvirt/virtqemud.log`), `ovn-controller`
  (`openvswitch/ovn-controller.log`) and `ovn-metadata-agent`
  (`neutron/ovn-metadata-agent.log`), all under `/var/log/containers`.
  Wrapper protocol stays version 2. `libvirt` and `ovn-controller` logs
  carry no request ids, so `--req-id` with one of them exits 1 with a fixed
  message before the config is read; `ovn-metadata-agent` logs through
  oslo.log and supports `--req-id`. `node-wrapper/install.yml` grants the
  read ACL on `libvirt/` and `openvswitch/` (step 5) where they exist and
  `uninstall.yml` removes it; on a node without them (a controller) these
  two services answer `log not available`. RHOSO does not offer these
  services.
- The RHOSP RCA reference (`openstack-rca/references/rhosp.md`) uses the
  new compute logs: VIF plugging failures (`vif_plugging_timeout`,
  `VirtualInterfaceCreateException`) are checked in `ovn-controller`
  (`Claiming lport`, southbound DB connection) and `ovn-metadata-agent`, and
  a new boot/spawn failure pattern (`Instance failed to spawn`,
  `libvirtError`, `qemu unexpectedly closed the monitor`) reads
  `nova-compute` and then `libvirt` around the error time. Every example
  passes `--since` and `--node <compute>` and never `--req-id` for
  `libvirt`/`ovn-controller`; lines without a request id are correlated
  only by time and instance/port UUID. RHOSO is unchanged (EDPM libvirt
  and OVN logs stay Unknown).

### Fixed
- `make wheelhouse` (`runtime/build-wheelhouse.sh`) no longer leaves
  `src/ostack_agent.egg-info/` in the checkout: pip now reads the project
  from a temporary copy of `pyproject.toml`, `README.md` and `src/` in a
  new `mktemp -d` directory under `/tmp` (mode 0700, never inside the
  repository), removed on every exit (a failed removal prints one warning
  line and keeps the exit code). The pip arguments are otherwise unchanged.
  An egg-info left by an earlier run is not removed; delete it once by hand.
  The test scanners that walk `src/` skip `*.egg-info` directories.
- `runtime/create-reader-credential.sh --dedicated-user` (also with
  `--role admin --accept-admin-risk`) with an existing credential
  `ostack-agent-reader` prints one error line only (`... already exists;
  remove it first with --revoke --dedicated-user`) and exits 1. The
  misleading second line `create failed; credential ... may exist: check
  ...` is gone: that check runs before any Keystone write. The identity
  block exits with an internal status 3 on that path only; every other
  identity failure (also after the role grant or password change), any
  other status and a signal still print the unknown-state hint. The
  non-dedicated path is unchanged.
- `ostack logs ovn-controller` parses vlog lines whose module carries a
  thread suffix, such as
  `...Z|14604|pinctrl(ovn_pinctrl0)|INFO|DHCPACK ...`: the module is now
  `name` or `name(thread)` (one optional suffix, same character class,
  no spaces). Before, these lines had no timestamp or level and `--since`
  dropped them (or attached them to an unrelated earlier line). The
  message keeps the whole module (`pinctrl(ovn_pinctrl0): DHCPACK ...`);
  malformed suffixes (`pinctrl()`, `pinctrl(a)(b)`, `pinctrl(a b)`, ...)
  stay unrecognized lines; other vlog, oslo.log and libvirt lines are
  unchanged.
- `runtime/install.sh` checks that the `C.UTF-8` locale is available before
  step 1 (before any `sudo` or host change) when steps 2-3 or 5 will run:
  `LC_ALL=C.UTF-8 locale charmap` (`locale` from `PATH`, trusted like
  `sudo`, stdin `/dev/null`, output never shown) must print exactly
  `UTF-8` and exit 0, else exit 1 with `the C.UTF-8 locale is not
  available (Ansible needs a UTF-8 locale); install glibc-minimal-langpack
  or glibc-langpack-en and run again`. Not run with both `--skip-nodes`
  and `--skip-config`.
- `runtime/install.sh`, `runtime/write-agent-config.sh` and
  `runtime/write-agent-ssh-trust.sh` run every `ansible-inventory`,
  `ansible-playbook` and `ansible` call with `LC_ALL=C.UTF-8`
  (`readonly ANSIBLE_LOCALE`); the script bodies keep `export LC_ALL=C`.
  Before, ansible-core 2.14 and later refused to run ("Ansible requires
  the locale encoding to be UTF-8; Detected None") on the director.
- A failing `ansible-inventory` no longer says "check the inventory file":
  `install.sh` prints `ansible-inventory --graph failed (see the Ansible
  error above)` after the Ansible stderr; the writer scripts keep the
  `--list` stderr in memory (at most 64 KiB, no file) and show only its
  first `ERROR:` line, cleaned (control characters dropped, non-ASCII as
  `?`, anything after a secret-like word replaced by `[REDACTED]`, at most
  300 characters), or `(no Ansible ERROR line)` without echoing anything.

### Changed
- The fixed HTTP 403 line of `ostack info`/`ostack events` and `ostack os` is
  now the same role-neutral text: `403: policy denies this for the current
  credential (final, not retried)`. It no longer assumes the reader role nor
  suggests asking an operator with admin, since the credential may hold any
  role. The `ostack os --help` 403 note, the agent persona, the openai-compat
  system prompt and the four skills (plus `references/rhosp.md`/`rhoso.md`)
  say the same: a 403 is final for any role (also admin) and is reported as
  a gap; they still forbid widening permissions, other credentials and offering
  a change to the cloud as a way around a refusal or a 403. Detection, exit codes and guards are
  unchanged.
- `ostack info port` (without `--all-projects`) now filters explicitly on
  the current project (`project_id=<current project>`), so an admin
  credential no longer lists the ports of every project; when the current
  project ID is not known it stops with
  `ostack: current project ID is not available; port list refused` (exit 1,
  no list).
- Docs: the RHOSP RCA reference states when a compute log line without a
  request id is evidence: a `libvirt` line on the same `--node` and time as
  the `nova-compute` error (within one minute) that carries the instance
  UUID or the same error text (`libvirtError`, `qemu unexpectedly closed
  the monitor`, the quoted qemu message); an `ovn-controller` line on the
  same `--node` between the boot/spawn start time and the `nova-compute`
  error time (not the one-minute rule: the VIF timeout is logged only after
  `vif_plugging_timeout`) that carries the port UUID or reports a lost
  southbound DB connection; any other line is context.
  `--since` only reaches back from now, so it must reach past the error
  time; after `... N earlier lines omitted` use `--json` (every record the
  node returned: at most the last 5000 lines of the current log file) or a
  narrower `--since`. A missing `Claiming lport` line counts only when the
  log answered, `--since` covers the boot time, the output is not cut and
  the oldest record returned is at or before the boot time; otherwise it is
  Unknown.
- Docs: the manual log ACL loop of `node-wrapper/INSTALL.md` step 5 skips a
  missing or symlinked directory (`libvirt/`, `openvswitch/` on a
  controller) instead of failing, and every recursive `setfacl` uses `-P`
  (`--physical`) so it never follows a symlink; the EDPM `nova` steps use
  `-R -P` too.

### Security
- `ostack os` with `openstack_cli` set: the admin-role check and the child
  `openstack` process now read the same `clouds.yaml`. One file is pinned per
  command, the first of `$HOME/.config/openstack/clouds.yaml` and
  `/etc/openstack/clouds.yaml` (`secure.yaml` likewise, or none); the
  current directory, `OS_CLIENT_CONFIG_FILE`, `XDG_CONFIG_HOME` and other
  `OS_*` variables are ignored. The role check loads the cloud only from
  that file (no environment variables, no vendor file) and closes its
  connection afterwards; the child gets the same path as
  `OS_CLIENT_CONFIG_FILE`/`OS_CLIENT_SECURE_FILE`. A missing or relative
  `HOME`, no `clouds.yaml`, or a symlink, non-regular, unreadable, oversized
  (over 1 MiB) or non-mapping YAML file (an empty `secure.yaml` too), a
  missing `cloud` entry, or an entry with a vendor profile (`profile:` or
  the legacy `cloud:` key, in `clouds.yaml` or `secure.yaml`) fails closed
  with `cannot verify the credential role; openstack_cli refused`; the
  subprocess path also refuses to run without a role check.
- `ostack os` with `openstack_cli` set (the child process path, not covered
  by the HTTP guard) is refused for an admin credential: before the binary
  is resolved or run, the role names of the reader cloud's token are read
  (one extra token request, through the HTTP guard; implied roles
  included). The `admin` role prints `openstack_cli is refused for an admin
  credential (the HTTP guard cannot protect a child process); remove
  openstack_cli from config.yaml`; roles that cannot be read fail closed
  with `cannot verify the credential role; openstack_cli refused` (exit 1,
  no detail echoed). The default in-process path is unchanged.
- HTTP guard on the API session: `ostack info`/`ostack events` connections
  are built with `readonly.check_http_request` on the keystoneauth1
  session's transport, so every request (SDK calls, discovery, token
  request, re-authentication, retries, redirects) is checked before it is
  sent: only `GET`/`HEAD` and the Keystone token `POST` to
  `<auth_url>/v3/auth/tokens` pass; anything else fails with a fixed
  message and exit 1 and never reaches the network. No connection is made
  when the `auth_url` is missing or invalid or the guard cannot be
  installed.
- `ostack os` runs python-openstackclient in-process by default (no
  `openstack_cli` in `config.yaml`, `[osc]` extra installed), behind the
  same HTTP guard: it is installed on the client manager's session right
  after osc_lib `setup_auth` and checked before the command runs (the
  openstacksdk `sdk_connection` must use that same session), so a write
  request fails with the fixed guard line and exit 1 and is never sent.
  Without python-openstackclient the fixed `openstack CLI not available`
  line is printed. Setting `openstack_cli` keeps the old child-process path
  (argv guard only, not covered by the HTTP guard). Output, error lines and
  redaction are the same on both paths; `ostack os --help` describes both.
- `runtime/setup-runtime-user.sh` reads each `.git` file with a single
  `dd iflag=nofollow,nonblock` open under `timeout` and decides the size
  limit from the bytes actually read: a file swapped for a symlink after the
  check is refused and a FIFO never makes the root script hang.
- `runtime/setup-runtime-user.sh --wheelhouse DIR` refuses a non-canonical
  path (symlink component, `.`, `..`, `//`, trailing `/`) and a bundle whose
  parent directories are not all owned by root or the invoking user or are
  writable by group or others (sticky directories such as `/tmp` are
  allowed), so another user cannot swap the bundle between the checks and
  the copy.
- Redaction (every `ostack` output, including normalized log lines) now
  hides qemu/libvirt secret forms: `data=`/`iv=` inside a qemu `secret`
  object on the command line (`-object secret,...`, `--object`,
  `object_add`) and in its JSON form (`-object '{"qom-type":"secret",...}'`,
  QMP `object-add`), the `key=` of a qemu RBD drive string
  (`rbd:pool/vol:...:key=...`) whatever its shape, and the password of an
  `iscsi://user%password@host` URL. `data=` outside a secret object, `id`,
  `keyid`, `format` and the master key `file` path stay visible.

## [0.1.0]

First version, used in RHOSP 17.1 lab tests. Strictly read-only throughout.

### Added
- M0: scaffold and guardrails: read-only allowlist guard (`readonly.py`),
  secret redaction, normalized log line format.
- M1: platform-agnostic OpenStack API reads (`ostack info`, `ostack events`).
- M2: RHOSP 17.1 adapter: ssh node wrapper (whitelisted checks only),
  `ostack logs`, `ostack node`, `ostack cp-health` (pacemaker, bundles,
  containers).
- M3, M3.5, M3.6: skills `openstack-info`, `trace-request-id`,
  `check-control-plane`, `openstack-rca`; lab fixes from two RHOSP 17.1
  lab tests; guarded `ostack os` (`list`/`show` only).
- M4: RHOSO 18 adapter (preview): CR status, EDPM node checks, pod logs
  without `pods/exec`.
- M4.5: operator launcher `ostack chat` / `ostack ask` with the read-only
  runtime profile and the nesting guard.
- M4.6: Ansible installer for the node wrapper (`install.yml`,
  `uninstall.yml`).
- M4.7: reader application credential helper
  (`runtime/create-reader-credential.sh`).
- M5: agent application `ostack-agent` (`chat`, `ask`, `eval`) with the
  `claude-code` and `openai-compat` providers and a full-screen chat.
- M5.1: lab fixes from the third RHOSP 17.1 lab test.
- M5.2: chat polish (banner, progress, markdown, scrolling), persona,
  `ostack-agent login` / `logout` / `status`.
- M5.3: install completeness: runtime user setup, Claude CLI install,
  `config.yaml` and ssh trust writers, `runtime/install.sh`,
  `ostack-agent doctor`.
- M5.4: append-only audit log and `ostack-agent audit`,
  `setup-runtime-user.sh --upgrade`, `runtime/remove-runtime-user.sh`.

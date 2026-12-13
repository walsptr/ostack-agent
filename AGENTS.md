# AGENTS.md — ostack-agent

Single source of truth for every coding agent working on this repo
(Claude Code, Codex, etc.). `CLAUDE.md` only points here.

## 1. Product
`ostack-agent` (brand: OStack Agent) is a kagent-like, **strictly read-only** AI operations
agent for OpenStack. It helps operators analyze, search and produce root cause
analysis (RCA) for incidents, and answer information questions.

Supported platforms (in this order of implementation):
1. RHOSP 17.1 (TripleO/director, Wallaby, podman, pacemaker)
2. RHOSO 18 (OpenStack on OpenShift, operators, EDPM data plane)
3. Upstream — kolla-ansible first; other deployers later

## 2. Architecture (do not deviate without writing a decision in docs/DECISIONS.md)
```
.claude/skills/            Markdown skills used by the runtime agent (Claude Code)
  openstack-info/          info questions
  trace-request-id/        follow req-xxx across services
  check-control-plane/     control plane health
  openstack-rca/           RCA workflow + references/<platform>.md
src/ostack_agent/          Python package, two entry points (below)
  cli.py                   `ostack`: read-only tool CLI; subcommands below
  agent_cli.py             `ostack-agent`: agent app (no args = chat, `chat`, `ask`, `eval`, `doctor`)
  agent_app.py             `ostack-agent ask`/`chat` via the in-process agent loop (openai-compat); `ask` via claude_runner (claude-code); `eval` replays fixture scenarios (openai-compat); line chat and full-screen chat banners (both providers) get one `credential:` line from ONE `credential_probe` call per chat via `chat_credential_role` (only an exact role class or None) + `credential_line` (default `doctor.probe_credential_role`; full-screen: called by `tui/run.py` after setup, before the screen opens, passed as `credential=` to `run_app`; fixed text only; the same class is set on the chat's `AuditSession.credential` before the first question; `ask`/`eval`/other commands never probe)
  agent/prompt.py          fixed system prompt + first-turn messages (pure)
  agent/tools.py           in-process `ostack(argv)` tool for the agent (allowlist, no subprocess)
  agent/skills.py          bounded `load_skill`/`read_reference` tools (shipped skill .md only, no symlinks)
  agent/transcript.py      in-memory transcript + redacted, size-capped markdown render (no file I/O)
  agent/live_text.py       redacted live answer buffer: complete, never-changing lines only (pure)
  tui/view.py              pure chat view model: blocks, redacted display lines, commands (no UI library)
  tui/controller.py        UI-less chat controller: one turn thread, cancel, history, slash commands
  tui/claude_controller.py UI-less claude-code chat controller: injected session, same interface
  tui/clipboard.py         pure OSC 52 sequence of full-screen `/copy` (base64 only, <= 64 KiB, no I/O); `/copy FILE.md` via `agent_app.copy_to_file` -> `export.write_export`
  tui/progress.py          pure TUI progress line: ASCII spinner, elapsed time, phase (no UI library)
  tui/line_spinner.py      line-mode chat spinner: stderr TTY only, fixed phase, erased before every write (stdlib)
  providers/openai_compat.py  openai-compat LLM provider (stdlib HTTP, no redirects, verified TLS, size/timeout caps)
  claude_runner.py         runs `claude -p` stream-json (fixed argv, stdin question, deadline/cancel watchdog, always reaped)
  export.py                file writer of `/export` and TUI `/copy FILE.md`: new .md, O_EXCL|O_NOFOLLOW, mode 0600
  provider_token.py        the other file writer: provider token in ~/.config/ostack-agent (passwd home, 0700/0600, atomic, stdlib)
  setup_token.py           pure parser of `claude setup-token` output: `render_screen`/`screen_text` (R5-1b: replay the bytes on a bounded virtual terminal (CSI cursor moves/erases, ESC 7/8/M/D/E/c, wide chars, <= `MAX_SCREEN_ROWS`, else None) and return the visible screen text; the runner searches only that text), `find_screen_token` (`find_token` + every `sk-ant-` line ends with the token as its last word), `stream_agrees` (every `sk-ant-` run of `clean_output` of the raw stream is a prefix of the screen token), `clean_output` (bytes <= 256 KiB, SGR and OSC (OSC 8 keeps its visible text)/DCS/SOS/PM/APC leave nothing; every other escape (CSI with a final other than `m` or none, two-char `ESC` 0x30-0x7E, nF like `ESC ( B`, broken `ESC`, 8-bit CSI), BS and other C1 controls = one soft `\n` that merges adjacent gap chars and line breaks (never a blank line inside a value); a soft break after a value char (last visible non-gap char before it an ASCII token/URL char) followed by ANY visible non-gap char (value char, frame, `é`, `!`, U+FFFD, ...; gaps ignored, no real line break between, SGR/strings not counted) gets the fixed `SPLIT_MARK` U+FFFD before its `\n`, so a value cut by an escape is refused (not a token end/URL delimiter); a real line break or text end after it = no mark; invalid UTF-8 also decodes to U+FFFD (harmless: only refuses); outside escapes TAB -> space and VT/FF/NEL/U+2028/U+2029 -> `\n` so words never join, linear), `find_login_url` (one https URL on an exact `LOGIN_URL_HOSTS` host, every candidate wrap-checked first (wrapped = None), then ending at text end/ASCII whitespace/non-URL printable ASCII, else ignored, never cut), `find_token` (one `sk-ant-` token passing `provider_token.valid_token`; a wrapped candidate = None, then the end rule: after optional zero-width chars the next char must be text end, ASCII whitespace, non-token printable ASCII, a `FRAME_CHARS` char or a visible `GAP_CHARS` char, never a token char; anything else (U+200C, U+00AD, `é`, controls, ...) = None); wrapped = followed by optional `GAP_CHARS` (space, tab, U+00A0, U+1680, U+2000-U+200A, U+202F, U+205F, U+3000, zero-width U+200B, U+2060, U+FEFF) then `\n` or a `FRAME_CHARS` char (box drawing U+2500-U+257F, block elements U+2580-U+259F, arrows U+2190-U+21FF, ASCII `|` `+`; never `-`/`=`/`_`), and the next line, stripped of gap+frame chars at both ends (or of spaces/tabs/box drawing only: either match refuses), is non-empty, all token (resp. URL) characters and does not start with `sk-ant-` (resp. `https://`), a one-word next line included (fail closed), each line looked at once (linear); fail closed to None, never raises, no I/O/process/socket
  setup_token_runner.py    runs `claude setup-token` on its own pty (R5-1b: URL/token from `setup_token.screen_text` of the whole buffer; token = `find_screen_token`, not on the screen before the code, not in the code, `stream_agrees`; a `CODE_REFUSED_TEXTS` text appearing after the code = outcome `code_refused` at once; deadline cut to `AFTER_CODE_TIMEOUT_S` 120 s after the code) (stdlib `os.openpty`, fixed 50x1000 window, echo off, argv exactly `[<abs claude path>, "setup-token"]`, no shell, `cwd /`, new session, env = one `launcher.child_env_copy` with `SECRET_ENV_VARS` refused like `claude_runner`): `setup_token.find_login_url` -> `on_url` once -> `read_code` -> code (1..512 printable ASCII, no space, no `sk-ant-`) + `\r` written to the pty (pending output drained first, screen before the code kept) -> token by the R5-1b rules above (rescan only on new bytes, at EOF and after the grace time); `SetupTokenResult` (`outcome` ok/no_url/no_token/invalid_code/code_refused/timeout/cancelled/failed/too_much_output, `token` only for ok, never in repr); total deadline (also checked after `read_code`; exit-status wait after EOF <= min(`KILL_WAIT_S`, time left), past it = timeout), output > `MAX_SCAN_BYTES` refused, `KeyboardInterrupt` = cancelled (also during shutdown); leader exit seen without reaping (`os.waitid` `WNOWAIT`), then group SIGTERM then group SIGKILL (also when the leader exited on its own; `killpg` ESRCH/EPERM -> leader only), only then reaped, never `killpg` after reap, pty fds closed, buffer zeroed; never prints/logs/writes; used by `ostack-agent login` (one-step flow, hook `agent_cli.setup_token_run`)
  tripleo_inventory.py     pure: TripleO `ansible-inventory --list` JSON -> config.yaml text (no I/O)
  config_writer.py         third file writer: `python -I -m ostack_agent.config_writer preview|write|check` (stdin inventory, ~/.config/ostack-agent/config.yaml, passwd home, 0600, atomic, --force backup, identical bytes = `unchanged` (no write); `check` read-only prints absent/unchanged/differs; not a console script)
  ssh_trust.py             pure: node ed25519 host keys -> known_hosts merge + managed ~/.ssh/config block (no I/O)
  ssh_writer.py            fourth file writer: `python -I -m ostack_agent.ssh_writer preview|write|check` (stdin host keys, ~/.ssh/known_hosts + managed ~/.ssh/config block, passwd home, ~/.ssh 0700 no symlink, 0600 atomic, backup of changed files, conflicts refused; `check` read-only from the same plan prints unchanged (write would change neither file)/differs; not a console script)
  audit.py                 fifth file writer: append-only audit log ~/.local/state/ostack-agent/audit.jsonl (passwd home, dir 0700 O_NOFOLLOW, file 0600 O_APPEND|O_NOFOLLOW, one redacted JSON line per question/tool event, never tool output, `question` records carry `credential` = exact role class of the chat or null (`ask` always null; legacy records without it still read, returned with null), operator from loginuid, size rotation x3; used by openai-compat `ask`, line chat and full-screen chat and by claude-code `ask`, line chat and full-screen chat: one session id per process/chat, question recorded before it is sent, fail-closed; read back by `ostack-agent audit` via `read_records` + pure `render_text`/`render_json`)
  doctor.py                `ostack-agent doctor`: read-only install checks (config, clouds.yaml, cloud-auth via a child `ostack info quota`, credential-expiry and credential-role via ONE child `ostack info credential --json` (run once, kept in `_State`; only `expires_in_seconds`/`expires_at`/`role`/`access_rules` parsed, never shown raw; admin role always WARN; the same argv/env child is also `probe_credential_role` for the line chat banner: no cloud-auth gate, `BANNER_CREDENTIAL_TIMEOUT` 8 s, returns only the role class or None, never raises), profile, RHOSP nodes wrapper `version` over ssh, provider CLI (login = `ostack-agent login` token via `provider_token.load_token` first: present PASS, unusable FAIL, else `lstat` of `~/.claude/.credentials.json`; token never kept or shown), overcloudrc/sudo isolation, extras, C.UTF-8 locale (WARN only); injected I/O and runners, only fixed `<venv bin>/ostack info quota`/`<venv bin>/ostack info credential --json`/`sudo -n true`/`claude --version`/`LC_ALL=C.UTF-8 /usr/bin/locale charmap` and the rhosp `ssh_argv` `version` request, network only in those children, no socket in-process, no OpenStack import, no write)
  version.py               `ostack-agent --version` line: package version + optional build commit from git-ignored package-data `BUILD_COMMIT` (O_NOFOLLOW, fstat regular, <= 128 bytes, lower-case hex 7-40, 40 shortened to 12; invalid ignored silently; no process, no network, no write, stdlib only)
  config.py                loads config.yaml (platform, endpoints, nodes)
  detect.py                platform auto-detection (config always wins)
  readonly.py              guard: refuses any non-read operation (argv of openstack/oc, and the HTTP guard
                           `check_http_request`: only GET/HEAD + POST to `<auth_url>/v3/auth/tokens`, installed
                           on the keystoneauth1 Session by `api/client.py` `default_connection_factory`, fail closed)
  api/                     OpenStack API reads (openstacksdk / openstack CLI)
  osc.py                   `ostack os` core: argv guard, format/cloud checks, path choice, shared failure
                           classification + strict JSON parse + redaction; `openstack_cli` set = that binary as a
                           child process (argv list, allowlisted env, cwd /, timeout; NOT behind the HTTP guard),
                           refused first when the reader token has the `admin` role or its roles cannot be read
                           (`role_check` = `cli.osc_role_check` -> `ReadOnlyCloud.current_role_names`, fail closed)
                           role check and child read ONE pinned clouds.yaml/secure.yaml (`pin_clouds_files`:
                           `$HOME/.config/openstack` then `/etc/openstack`, regular file; child via `OS_CLIENT_CONFIG_FILE`)
  osc_inprocess.py         default `ostack os` path (no `openstack_cli`): python-openstackclient `OpenStackShell`
                           in-process ([osc] extra), HTTP guard installed right after osc_lib `setup_auth` and
                           verified fail closed before the command (session guarded, `sdk_connection` on the same
                           session); OS_* env, std streams, logging, locale restored; one run at a time (lock)
  platform/base.py         abstract adapter interface
  platform/rhosp.py        ssh + pcs + /var/log/containers
  platform/rhoso.py        oc + CR status + EDPM ssh
  platform/kolla.py        ssh + /var/log/kolla
  normalize.py             one log record format for all platforms
node-wrapper/              Bash ForceCommand wrapper installed on nodes (whitelist)
tests/fixtures/<platform>/ captured sample outputs/logs, scrubbed
```
Entry points: `ostack-agent` is the agent application (no arguments or
`chat` = interactive session, `ask` = one question, `eval` = score the agent
on recorded fixture scenarios without running any tool, `login`/`logout` =
store/remove the provider token without reading `config.yaml` (`login` with
stdin and stderr on a terminal and no argument = one step: the claude of
`launcher.find_claude` (shared with `preflight`: passwd-home
`~/.local/bin/claude`, else `PATH` of `launch_env`) runs `setup-token`
through `setup_token_runner.run_setup_token` (env `launch_env(os.environ)`,
600 s), only a fixed line + the parsed URL shown, code read without echo,
each non-ok outcome one fixed line naming `login --manual`, exit 1;
`login --manual` or a non-terminal stdin = the paste flow, no process;
`logout` runs no process), `status` = provider, model and login
state from `config.yaml` and the token file, no process, no write, never a
secret or path, `doctor` = installation checks (config, `clouds.yaml`,
cloud authentication, reader credential expiry and role class, runtime profile, RHOSP
nodes answer the wrapper `version` over ssh, Claude CLI version and login (the `ostack-agent login` token first),
`overcloudrc` and sudo isolation, extras, `C.UTF-8` locale for the install
scripts; PASS/WARN/FAIL lines or `--json`,
exit 1 on FAIL), only the fixed `<venv bin>/ostack info quota` and
`<venv bin>/ostack info credential --json` (child processes with a minimal
env, the only connections to the cloud, output never shown; the expiry is
parsed strictly from `expires_in_seconds`), `/usr/bin/sudo -n
true`, `claude --version` and `LC_ALL=C.UTF-8 /usr/bin/locale charmap`
(output only compared to `UTF-8`, never shown) with a minimal env and the allowlisted
`ssh <node> version`, no in-process socket, no write, `audit [--since]
[--limit] [--json]` = read the audit log back (oldest first, one cleaned
redacted line per record, read-only: no file/dir created, no lock, no
config/token read, no process); it reuses the
launcher of
`ostack chat`/`ostack ask` and rejects every tool subcommand and any unknown
command or option with exit 2 and a fixed line that never echoes it; every
usage error of `chat`/`ask`/`eval`/`doctor`/`audit` is also exit 2 with a fixed line, before
the nesting guard).
`ostack` is the read-only tool CLI that the skills call; the runtime profile
allows only `Bash(ostack:*)` and denies `Bash(ostack chat:*)`,
`Bash(ostack ask:*)` and `Bash(ostack-agent:*)`. Nesting guard: every launched
session gets `OSTACK_AGENT_SESSION=1` (`launcher.launch_env`), and every agent
entry point (`ostack chat`/`ask`, `ostack-agent` with or without
`chat`/`ask`/`eval`/`login`/`logout`/`status`/`doctor`/`audit`)
exits 1 before reading the config when `OSTACK_AGENT_SESSION` or `CLAUDECODE`
is set; the tool commands are not affected. Read
tool modules must never import `agent_cli`, `agent_app`, `agent/`,
`providers/`, `tui/`, `export`, `provider_token`, `setup_token`, `setup_token_runner`, `config_writer`,
`ssh_writer`, `doctor` nor `audit`.

`ostack` CLI surface (skills only ever call these):
- `ostack detect`
- `ostack info <resource> [id]` (server, hypervisor, service, agent, port, volume, quota ...)
- `ostack events server <id>` (instance actions incl. request_id)
- `ostack logs <service> [--req-id ID] [--since 1h] [--node N]`
- `ostack cp-health`
- `ostack node <node> <whitelisted-check>`
- `ostack os <resource> <list|show> [args] [--json] [--long]` (guarded
  python-openstackclient, in-process behind the HTTP guard by default, or the
  `openstack_cli` binary as a child process when set; pairs from
  `readonly.OPENSTACK_COMMANDS`, see `ostack os --help`)

Normalized log line: `timestamp(ISO8601 UTC) | node | service | level | message`.
All commands: compact text by default, `--json` optional. Keep output short —
it is fed to an LLM.

## 3. Hard rules
- **Read-only, enforced in code.** `readonly.py` must allowlist operations.
  No create/update/delete/set/unset/migrate/reboot/exec paths, ever. Tests must
  prove forbidden commands are rejected.
- Every in-process OpenStack API request goes through the HTTP guard
  (`readonly.check_http_request` on the keystoneauth1 Session's transport):
  only GET/HEAD, plus POST to exactly `<auth_url>/v3/auth/tokens`. A connection
  is only built with the guard installed (fail closed); never create a
  keystoneauth/openstacksdk session or connection any other way. Refusal
  messages are fixed and never echo the method or URL.
- No generic "run arbitrary command" feature anywhere (CLI or node wrapper).
- RHOSO: never use `pods/exec` / `oc rsh`; run openstack CLI locally with
  app credentials. Kolla: do not require docker group; read /var/log/kolla.
- Redact secrets in any output (passwords, transport_url, tokens, keys).
- Never commit real hostnames, IPs, credentials. Fixtures must be scrubbed.
- Python 3.9 compatible (RHEL 9). Minimal deps: openstacksdk, pyyaml, typer.
  `oc`/`ssh` via subprocess with argument lists (no shell=True).
- The development environment must NOT hold production credentials.
  Integration tests against a lab use reader-only credentials from env vars and
  are skipped when env vars are absent.

## 4. Definition of done (per task)
1. Code + unit tests (fixtures-based) pass: `pytest -q`
2. `ruff check .` and `ruff format --check .` clean
3. `bandit -q -r src` no medium/high findings
4. reviewer agent approved (code quality + security checklist)
5. docs updated (README usage, skill docs if CLI changed)
6. one git commit: `<milestone>: <task>` with a short body

## 5. Multi-agent loop protocol
State lives in files, not in chat memory:
- `docs/ROADMAP.md` — milestones and tasks with acceptance criteria
- `docs/PROGRESS.md` — current status, done list, next task, iteration log
- `docs/DECISIONS.md` — decisions made autonomously + open questions for the human

One iteration = one task:
1. **planner** reads ROADMAP/PROGRESS/code, picks the next smallest valuable task
   (or splits one), writes it to PROGRESS "Next task" with acceptance criteria.
2. **coder** implements it with tests.
3. **tester** runs the DoD checks, reports failures.
4. **reviewer** reviews the diff (quality + security + read-only rules).
5. Fix loop: coder ↔ tester/reviewer, max 3 rounds. If still failing, mark the
   task blocked in PROGRESS with reason and move on to another task.
6. Commit, update PROGRESS (done list + iteration log line).
7. When every milestone up to the configured target is done, set
   `STATUS: DONE`. If nothing can proceed without the human, set
   `STATUS: BLOCKED` and explain in DECISIONS.md.

When an ambiguous choice arises, do not stop: choose the safest reasonable
option, record it in DECISIONS.md, continue.

Language: code, comments and commit messages in English. Human-facing summaries
in PROGRESS.md and DECISIONS.md in Bahasa Indonesia.

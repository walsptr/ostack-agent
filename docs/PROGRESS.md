STATUS: IN_PROGRESS
TARGET: M3

## Ringkasan
M0 hampir selesai. Scaffold paket sudah ada: `pyproject.toml` (src layout, Python >=3.9),
CLI typer `ostack`/`ostack-agent` dengan 6 subcommand stub (exit 2, pesan ke stderr),
`Makefile` dengan `make check` (pytest, ruff, ruff format, bandit), README.
Readonly guard (`readonly.py`) selesai: fungsi murni default-deny untuk argv `openstack`
(hanya list/show), `oc` (get/describe/logs, tanpa secret/oauth, output format di-allowlist,
tanpa ganti kubeconfig/context) dan metode HTTP (GET/HEAD). Belum dihubungkan ke CLI.
Redact helper (`redact.py`) selesai, termasuk perbaikan anchor `_URL_AUTH_RE`
(skema diawali `+`/digit kini teredaksi). Belum dihubungkan ke CLI.
Config loader (`config.py`) selesai: `load_config()` dengan urutan path → `OSTACK_CONFIG` →
`./config.yaml` → `~/.config/ostack-agent/config.yaml` → default; hanya `yaml.safe_load`;
validasi ketat (platform, nama node/ssh_user/address, unik, tolak nilai mirip opsi ssh);
menolak kunci rahasia di level mana pun; error tidak pernah mengulang nilai/kunci rahasia;
tahan anchor rekursif/billion laughs; semua error YAML → `ConfigError`. `nodes`/`roles`
berupa tuple. `config.example.yaml` fiktif. 832 test total. Belum dihubungkan ke CLI.
Sisa M0: GitHub Actions (termasuk job Python 3.9).
Ditunda (lihat DECISIONS.md): kunci YAML duplikat diterima diam-diam; `./config.yaml` di cwd
dipercaya (tinjau saat CLI memakai config); format path di pesan error belum seragam.

## Next task
(diisi oleh planner)

## Selesai
- M0: pyproject, typer CLI skeleton with stub commands, and `make check` tooling
- M0: readonly guard (allowlist) with tests proving write ops are rejected
- M0: redact helper with tests
- M0: config loader + config.example.yaml (plus `_URL_AUTH_RE` fix)

## Blocked
-

## Iteration log
<!-- satu baris per iterasi: YYYY-MM-DD HH:MM | task | hasil | commit -->
2026-11-28 15:59 | M0: pyproject, typer CLI skeleton, make check | sukses (21 test, ruff/bandit bersih, reviewer APPROVE) | M0: pyproject, typer CLI skeleton with stub commands, and make check tooling
2026-11-28 | M0: readonly guard (allowlist) | sukses setelah 1 putaran perbaikan (reviewer REJECT: kebocoran file lokal via -o *-file, override auth-url, kubeconfig/context, oauthclients; diperbaiki), 225 test, ruff/bandit bersih, reviewer APPROVE | M0: readonly guard (allowlist) with tests proving write ops are rejected
2026-11-28 16:25 | M0: redact helper | sukses setelah 2 putaran perbaikan (tester: *_secret_key, env pair k8s, adminPass, set/bytes; reviewer REJECT: passphrase, kek Barbican, ReDoS regex URL, key Ceph; diperbaiki), 635 test, ruff/bandit bersih, reviewer APPROVE (1 temuan LOW jadi follow-up) | M0: redact helper with tests
2026-11-28 | M0: config loader + config.example.yaml (+ _URL_AUTH_RE fix) | sukses setelah 3 putaran perbaikan (reviewer REJECT: kunci berisi rahasia ter-echo di error, RecursionError pada anchor rekursif; tester: ValueError lalu KeyError/IndexError/AttributeError dari konstruktor YAML lolos tanpa ConfigError; semua diperbaiki), 832 test, ruff/bandit bersih, reviewer APPROVE | M0: config loader + config.example.yaml

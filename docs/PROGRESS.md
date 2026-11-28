STATUS: IN_PROGRESS
TARGET: M3

## Ringkasan
M0 berjalan. Scaffold paket sudah ada: `pyproject.toml` (src layout, Python >=3.9),
CLI typer `ostack`/`ostack-agent` dengan 6 subcommand stub (exit 2, pesan ke stderr),
`Makefile` dengan `make check` (pytest, ruff, ruff format, bandit), README minimal.
Readonly guard (`readonly.py`) selesai: fungsi murni default-deny untuk argv `openstack`
(hanya list/show), `oc` (get/describe/logs, tanpa secret/oauth, output format di-allowlist,
tanpa ganti kubeconfig/context) dan metode HTTP (GET/HEAD); 225 test. Belum dihubungkan ke CLI.
Sisa M0: redact helper, config + `config.example.yaml`, GitHub Actions (termasuk job Python 3.9).

## Next task
(diisi oleh planner)

## Selesai
- M0: pyproject, typer CLI skeleton with stub commands, and `make check` tooling
- M0: readonly guard (allowlist) with tests proving write ops are rejected

## Blocked
-

## Iteration log
<!-- satu baris per iterasi: YYYY-MM-DD HH:MM | task | hasil | commit -->
2026-11-28 15:59 | M0: pyproject, typer CLI skeleton, make check | sukses (21 test, ruff/bandit bersih, reviewer APPROVE) | M0: pyproject, typer CLI skeleton with stub commands, and make check tooling
2026-11-28 | M0: readonly guard (allowlist) | sukses setelah 1 putaran perbaikan (reviewer REJECT: kebocoran file lokal via -o *-file, override auth-url, kubeconfig/context, oauthclients; diperbaiki), 225 test, ruff/bandit bersih, reviewer APPROVE | M0: readonly guard (allowlist) with tests proving write ops are rejected

STATUS: IN_PROGRESS
TARGET: M3

## Ringkasan
M0 berjalan. Scaffold paket sudah ada: `pyproject.toml` (src layout, Python >=3.9),
CLI typer `ostack`/`ostack-agent` dengan 6 subcommand stub (exit 2, pesan ke stderr),
`Makefile` dengan `make check` (pytest, ruff, ruff format, bandit), README minimal.
Readonly guard (`readonly.py`) selesai: fungsi murni default-deny untuk argv `openstack`
(hanya list/show), `oc` (get/describe/logs, tanpa secret/oauth, output format di-allowlist,
tanpa ganti kubeconfig/context) dan metode HTTP (GET/HEAD). Belum dihubungkan ke CLI.
Redact helper (`redact.py`) selesai: `redact_text`/`redact_obj` meredaksi kunci sensitif
(password, secret, token, passphrase, kek, *_secret_key, dll.), kredensial URL, header auth,
blok PEM private key, token fernet, key Ceph, env pair Kubernetes; idempoten, tanpa false
positive pada field operasional; 635 test total. Belum dihubungkan ke CLI.
Sisa M0: config + `config.example.yaml`, GitHub Actions (termasuk job Python 3.9).
Follow-up kecil: `_URL_AUTH_RE` melewatkan skema yang diawali setelah `+`/digit
(mis. `+rabbit://u:p@h/`); perbaiki dengan anchor `(?<![A-Za-z0-9+.\-])[A-Za-z0-9+.\-]*://` + test.

## Next task
(diisi oleh planner)

## Selesai
- M0: pyproject, typer CLI skeleton with stub commands, and `make check` tooling
- M0: readonly guard (allowlist) with tests proving write ops are rejected
- M0: redact helper with tests

## Blocked
-

## Iteration log
<!-- satu baris per iterasi: YYYY-MM-DD HH:MM | task | hasil | commit -->
2026-11-28 15:59 | M0: pyproject, typer CLI skeleton, make check | sukses (21 test, ruff/bandit bersih, reviewer APPROVE) | M0: pyproject, typer CLI skeleton with stub commands, and make check tooling
2026-11-28 | M0: readonly guard (allowlist) | sukses setelah 1 putaran perbaikan (reviewer REJECT: kebocoran file lokal via -o *-file, override auth-url, kubeconfig/context, oauthclients; diperbaiki), 225 test, ruff/bandit bersih, reviewer APPROVE | M0: readonly guard (allowlist) with tests proving write ops are rejected
2026-11-28 16:25 | M0: redact helper | sukses setelah 2 putaran perbaikan (tester: *_secret_key, env pair k8s, adminPass, set/bytes; reviewer REJECT: passphrase, kek Barbican, ReDoS regex URL, key Ceph; diperbaiki), 635 test, ruff/bandit bersih, reviewer APPROVE (1 temuan LOW jadi follow-up) | M0: redact helper with tests

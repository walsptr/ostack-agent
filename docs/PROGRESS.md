STATUS: IN_PROGRESS
TARGET: M3

## Ringkasan
M0 selesai. Scaffold paket: `pyproject.toml` (src layout, Python >=3.9), CLI typer
`ostack`/`ostack-agent` dengan 6 subcommand stub (exit 2, pesan ke stderr), `Makefile`
dengan `make check` (pytest, ruff, ruff format, bandit), README.
Readonly guard (`readonly.py`): fungsi murni default-deny untuk argv `openstack` (list/show),
`oc` (get/describe/logs, tanpa secret/oauth, output format di-allowlist, tanpa ganti
kubeconfig/context) dan metode HTTP (GET/HEAD).
Redact helper (`redact.py`) termasuk perbaikan anchor `_URL_AUTH_RE`.
Config loader (`config.py`): urutan path → `OSTACK_CONFIG` → `./config.yaml` →
`~/.config/ostack-agent/config.yaml` → default; `yaml.safe_load`; validasi ketat; menolak
kunci rahasia; error tidak mengulang nilai rahasia. `config.example.yaml` fiktif.
CI GitHub Actions (`.github/workflows/ci.yml`): `make check` pada Python 3.9 (`ubuntu-22.04`)
dan 3.13 (`ubuntu-latest`), `permissions: contents: read`, tanpa secret; diuji oleh
`tests/test_ci_workflow.py`. Bukti run hijau di GitHub menunggu repo di-push.
M1 dimulai: facade read-only openstacksdk (`api/client.py`, hanya `servers`/`get_server`/
`find_server`), renderer output ringkas/JSON yang diredaksi (`output.py`, batas 40 baris),
dan `ostack info server [ID]` berfungsi end-to-end dengan validasi ID; `keystoneauth1`
dideklarasikan eksplisit. `ostack events server <ID|nama>` berfungsi: facade
`server_actions` (hanya baca), kolom `start_time | action | request_id | user_id | message`
urut kronologis, request_id utuh, pemotongan membuang action terlama, `--json` teredaksi,
tanpa event per action (traceback/details tidak pernah diambil). 970 test total.
Resource `info` lain (hypervisor, service, agent, port, volume, quota) belum.
Follow-up: guard HTTP-level `check_http_method` pada session; limit paging `servers()`;
fallback ID saat `find_server` tanpa `id` (sebaiknya `server not found`); strip sekuens CSI
utuh di output; helper `set_actions` di fake cloud.
Ditunda (lihat DECISIONS.md): kunci YAML duplikat; kepercayaan `./config.yaml`; format path
error; pengetatan test CI (pin `@main`, langkah setup-python, runner 3.9).

## Next task
-

## Selesai
- M0: pyproject, typer CLI skeleton with stub commands, and `make check` tooling
- M0: readonly guard (allowlist) with tests proving write ops are rejected
- M0: redact helper with tests
- M0: config loader + config.example.yaml (plus `_URL_AUTH_RE` fix)
- M0: GitHub Actions workflow running make check (Python 3.9 + latest)
- M1: read-only API client facade + output renderer + `ostack info server [ID]`
- M1: `ostack events server <ID>` (instance actions with request_id)

## Blocked
-

## Iteration log
<!-- satu baris per iterasi: YYYY-MM-DD HH:MM | task | hasil | commit -->
2026-11-28 15:59 | M0: pyproject, typer CLI skeleton, make check | sukses (21 test, ruff/bandit bersih, reviewer APPROVE) | M0: pyproject, typer CLI skeleton with stub commands, and make check tooling
2026-11-28 | M0: readonly guard (allowlist) | sukses setelah 1 putaran perbaikan (reviewer REJECT: kebocoran file lokal via -o *-file, override auth-url, kubeconfig/context, oauthclients; diperbaiki), 225 test, ruff/bandit bersih, reviewer APPROVE | M0: readonly guard (allowlist) with tests proving write ops are rejected
2026-11-28 16:25 | M0: redact helper | sukses setelah 2 putaran perbaikan (tester: *_secret_key, env pair k8s, adminPass, set/bytes; reviewer REJECT: passphrase, kek Barbican, ReDoS regex URL, key Ceph; diperbaiki), 635 test, ruff/bandit bersih, reviewer APPROVE (1 temuan LOW jadi follow-up) | M0: redact helper with tests
2026-11-28 | M0: config loader + config.example.yaml (+ _URL_AUTH_RE fix) | sukses setelah 3 putaran perbaikan (reviewer REJECT: kunci berisi rahasia ter-echo di error, RecursionError pada anchor rekursif; tester: ValueError lalu KeyError/IndexError/AttributeError dari konstruktor YAML lolos tanpa ConfigError; semua diperbaiki), 832 test, ruff/bandit bersih, reviewer APPROVE | M0: config loader + config.example.yaml
2026-11-28 | M0: GitHub Actions workflow (make check, Python 3.9 + 3.13) | sukses tanpa putaran perbaikan (tester PASS, 843 test, ruff/bandit bersih; reviewer APPROVE dengan 3 temuan LOW di test + 1 catatan docs, dicatat sebagai follow-up) | M0: GitHub Actions workflow running make check (Python 3.9 + latest)
2026-11-28 | M1: read-only API client facade + output renderer + info server | sukses setelah 1 putaran perbaikan (reviewer REJECT: keystoneauth1 tidak dideklarasikan; juga ID '.'/'..' dan fallback JSON tanpa redaksi; diperbaiki), 931 test, ruff/bandit bersih, reviewer APPROVE (2 temuan LOW jadi follow-up) | M1: read-only API client facade + output renderer + ostack info server
2026-11-28 | M1: ostack events server <ID> | sukses tanpa putaran perbaikan (tester PASS, 970 test, ruff/bandit bersih; reviewer APPROVE dengan 3 temuan LOW/Info jadi follow-up) | M1: ostack events server <ID> (instance actions with request_id)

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
tanpa event per action (traceback/details tidak pernah diambil).
`ostack info hypervisor [ID|nama]` dan `ostack info service [ID]` berfungsi: facade menambah
`hypervisors`/`find_hypervisor`/`get_hypervisor`/`services` (hanya baca; enable/disable/
forced_down/delete service ditolak), `cpu_info` tidak pernah tampil, field yang hilang di
microversion ≥ 2.88 tampil `-`, lookup service = pencocokan ID persis sisi klien, warning
deprecation openstacksdk diredam. `find_*` tanpa `id` kini `not found` (exit 1).
`ostack info agent [ID]` dan `ostack info port [ID|nama]` berfungsi: facade `ReadOnlyNetwork`
(hanya `agents`/`get_agent`/`ports`/`get_port`/`find_port`), satu koneksi lazy dipakai bersama
compute; `configurations` agent dan `binding:profile`/`binding:vif_details` port tidak pernah
tampil; `fixed_ips` ringkas `subnet_id=ip`.
`ostack info volume [ID|nama]` berfungsi: facade `ReadOnlyBlockStorage` (hanya `volumes`/
`get_volume`/`find_volume`, koneksi lazy bersama), kolom `id | name | status | size | volume_type |
attached_to | host`; `metadata`, `volume_image_metadata`, `encryption_key_id`, `connection_info`
tidak pernah tampil.
`ostack info quota [PROJECT_ID]` berfungsi: default project saat ini (`current_project_id`), ID
divalidasi; tabel `service | resource | limit | in_use | reserved` dari allowlist tetap 18 resource
(compute → network → volume), menerima bentuk mentah API dan `to_dict()` openstacksdk; layanan yang
gagal tampil sebagai baris `(unavailable)` dengan error teredaksi di baris terpisah setelah tabel
(exit 1 hanya bila ketiganya gagal); `--json` menambah field `error`. Koneksi `ReadOnlyCloud` kini
di slot privat (name-mangled) sehingga `_conn`/`connection` memicu `ReadOnlyViolation`. 1258 test total.
**M1 selesai.** Berikutnya: M2 (adapter RHOSP 17.1).
M2 dimulai: `normalize.py` (fungsi murni, tanpa I/O) mem-parse baris oslo.log RHOSP 17.1 ke `LogRecord` beku (timestamp UTC, node, service, level, message, request_ids); baris tak dikenali tetap dikembalikan dengan level `-`; pesan dibersihkan (escape ANSI dan semua karakter tak tercetak dihapus sebelum redaksi, lalu dipotong 300 karakter); `format_record` menghasilkan baris ternormalisasi `timestamp | node | service | level | message` yang diredaksi; `validate_req_id` dan `parse_since` (maks 30 hari) siap untuk `ostack logs`. Helper `output.one_line`/`truncate` kini publik; `.gitignore` `logs/` → `/logs/` agar fixture `tests/fixtures/rhosp/logs/` ikut di-commit. 1429 test total.
Node wrapper `node-wrapper/ostack-node-wrapper.sh` (ForceCommand, `#!/bin/bash -p`, `set -f`, `LC_ALL=C`, PATH tetap) hanya membaca `SSH_ORIGINAL_COMMAND`: `version`, `list-services`, `tail <svc> [N]` (1–5000, default 500), `grep-req <svc> <req-id>` (`grep -a -i -F -m 2000`), `check uptime|df|free` (`timeout 10 df -hPl`); 11 service dipetakan ke path log tetap di bawah `/var/log/containers`; input ditolak (exit 2) tanpa echo; log hilang/symlink/direktori → exit 1 `log not available` tanpa path. `node-wrapper/INSTALL.md`: user `ostack-ro`, `Match User` + `ForceCommand`, `AuthorizedKeysFile` milik root, home milik root, ACL hanya pada 6 direktori service. Test lingkungan jahat (BASH_ENV, BASH_FUNC_*, SHELLOPTS) lewat eksekusi langsung. 1590 test total.
Adapter platform RHOSP: `platform/base.py` (`PlatformAdapter` abstrak dengan satu method `fetch_logs` → `LogResult` berisi `records`/`skipped`/`errors`) dan `platform/rhosp.py` (`RhospAdapter`, runner+clock di-inject; argv ssh tetap `BatchMode=yes`, `StrictHostKeyChecking=yes`, tanpa forwarding/TTY, `--` sebelum address; remote command hanya `tail`/`grep-req` dengan `SERVICES` identik dengan wrapper; semua input divalidasi sebelum runner dipanggil; stdout dibatasi 2 MiB/5000 baris, dipisah hanya pada `\n`, setiap baris lewat `normalize.parse_line`; filter since/req-id di klien; gabungan node urut timestamp; exit 1 → skipped, 2 → rejected, 255/timeout → error ringkas teredaksi; error hanya bila semua node gagal). Wiring CLI `ostack logs` belum. 1691 test total.
`ostack logs <service> [--req-id] [--since] [--node] [--json]` berfungsi untuk `platform: rhosp`: validasi service/req-id/since/node sebelum adapter dibuat (input tidak digemakan), `auto`/`rhoso`/`kolla` exit 1, output teks 40 baris terbaru + penanda `... N earlier lines omitted`, baris skipped/error per node (maks 5), `--json` `{records, skipped, errors}`, exit 0 bila minimal satu node berhasil. Bypass redaksi karakter kontrol diperbaiki: `normalize._clean` me-redaksi beberapa varian baris dengan `redact.mask_text` (panjang tetap) dan menggabungkan mask-nya, lalu `redact_text` sekali lagi; diuji fuzz karakter kontrol di setiap posisi. `PlatformError.errors` membawa alasan per node. 2048 test total.
Bypass redaksi lewat escape sequence diperbaiki: `_ANSI_RE` mengenali CSI tanpa byte final, nF (`\x1b(B`, juga tanpa byte final), dan escape 2-byte Fp/Fe/Fs; helper `_escapes` mengenali escape yang disisipi karakter tersembunyi; `_clean` menambah varian "byte final tetap sebagai teks" (union mask) dan `_withhold_from` mengganti sisa baris dengan `[withheld: escape sequences near possible secret]` bila ada escape non-SGR atau SGR di dekat fragmen kunci; baris berwarna biasa tetap terbaca. `_logs_text` memotong record sebelum `format_record`; `_check_log_limits` memastikan batas ≥ 2. 2580 test total.
Sisa bypass redaksi ditutup: `redact.py` jalur teks kini meredaksi kunci sensitif berprefiks huruf/angka (termasuk Unicode) tanpa pemisah (`7password=`, `dbpassword:`, `xtoken=`, `--xpassword`, `épassword=`), negatif `password_expires_at`/`key_name`/`public_key` tetap; `normalize` mengenali escape C1 8-bit (CSI `\x9b`, OSC `\x9d`, DCS/SOS/PM/APC `\x90`/`\x98`/`\x9e`/`\x9f`) dan backspace `\x08` sebagai pemicu withhold, serta karakter tak terlihat printable (U+034F, U+115F, U+1160, U+17B4/5, U+180B–180F, U+3164, U+FE00–FE0F, U+FFA0, U+E0100–E01EF) sebagai hole. 3298 test total.
`ostack node <NODE> <CHECK> [--json]` berfungsi untuk `platform: rhosp`: `NODE_CHECKS = (uptime, df, free)` identik dengan wrapper (diuji), `check_command`/`ssh_argv` hanya menerima `check <nama>` dari allowlist; `RhospAdapter.node_check` memvalidasi check+node sebelum runner; output wrapper dibatasi 64 KiB/200 baris, dipisah pada `\n`, dibersihkan+diredaksi lewat `normalize.clean_line` (≤300 karakter; spasi beruntun diciutkan sehingga kolom `df`/`free` tidak rata); pemetaan exit code dibagi dengan `fetch_logs` (`_run`/`_exit_error`); CLI: validasi check → config → platform → node → adapter, teks ≤40 baris dengan header `node: … | check: …`, `--json` `{node, check, lines}`. 3393 test total. Sisa M2: `cp-health`, `detect.py`.
Follow-up `node`: pindahkan cek `NODE_MAX_LINES < 3` ke level modul; `ReadOnlyViolation` tak terjangkau di except `node`; output satu baris >64 KiB tanpa newline tampil `(no output)` tanpa penanda terpotong; tabel per-perintah di `ssh_argv` bila perintah wrapper bertambah.
Gap `redact_obj` kunci menempel ditutup: kunci dict yang **berakhir** dengan kata rahasia (`_KEY_CORE`) atau `authorization` kini diredaksi dengan prefiks apa pun (huruf Unicode, `:`, `/`), case-insensitive, linear (kunci 100k karakter < 1 detik); `password_expires_at`/`key_name`/`public_key` dll tetap tampil; pengecualian eksplisit `NON_SENSITIVE_FLAG_KEYS` (`automountserviceaccounttoken`, `lock_password`) hanya untuk nilai bool/None; test memastikan tidak ada nama field `api/` yang dianggap sensitif. 3588 test total.
Normalisasi nama kunci `redact_obj` selesai: helper `_norm_key` (hapus kategori Cc/Cf/Cs/Zl/Zp/Zs/Mn/Me + filler U+115F/U+1160/U+3164/U+FFA0/U+17B4/U+17B5/U+2800, lalu `casefold()`) dipakai `_is_sensitive_key`, `_is_exempt_flag` (beda `strip()`/`rstrip()` hilang) dan pembanding parent `tls`/`ssl`; kunci `os-password\u200b`, `password\x00`, `pass\u200bword`, soft hyphen, BOM, NBSP, combining mark kini diredaksi; jalur objek menambah `credentials?`/`cookies?` (negatif `credential_id`/`cookie_name` tetap tampil); pemindai field `api/` di test kini mengambil semua kontainer string tingkat modul; fuzz 12 karakter × 6 kunci dasar; kunci 100k karakter < 1 detik. 3642 test total. Celah NFKC/fullwidth ini sudah ditutup (lihat paragraf berikut).
Normalisasi kompatibilitas nama kunci `redact_obj` selesai: `_norm_key` kini hapus karakter tak terlihat → NFKD → casefold → NFKD → hapus lagi (NFKD dipilih, bukan NFKC, agar aksen precomposed `tokeń`/`secrét` ikut terlipat; hasil stabil untuk semua code point); kunci fullwidth, huruf matematis, circled/superscript, long s `ſecret`, parent `ｔｌｓ`/`ｓｓｌ`, dan pasangan env Kubernetes fullwidth kini diredaksi; negatif (`password_expires_at`, `key_name`, `public_key`, `credential_id`, `cookie_name`, termasuk versi fullwidth/beraksen) tetap tampil; `_KEY_END_RE` hanya dicocokkan pada 64 karakter terakhir (test menjamin regex tetap terbatas); pengecualian flag ditolak untuk kunci >256 karakter (fail-closed); kunci 100k U+FDFA ~0,1–0,2 detik. 3695 test total. Keterbatasan diketahui: homoglyph lintas skrip (Cyrillic/Greek). Follow-up reviewer: hitung status parent TLS/SSL sekali per dict (bukan per kunci `key`); test batas regex menghitung lebar maksimum regex alih-alih hardcode; ganti nama `NFKC_KEYS`/`test_nfkc_*` menjadi nfkd/compat. Sisa M2: `cp-health`, `detect.py`.
Follow-up redaksi lain: header `aAuthorization:` berprefiks; `\r`/C1 satu byte (`\x84`, `\x85`, `\x8d`) dihapus diam-diam (tidak bocor); withhold terlalu luas pada baris berwarna yang memuat kata `token`/`auth`/`pass`; `tests/test_cli_logs.py:415` terima `WITHHELD` hanya untuk input ber-escape; varian hole campuran >16 hole/>4096 karakter; `--json` tanpa batas 40 baris; timing test 100k juga untuk `mask_text`.
Follow-up adapter: baca stdout secara streaming (sekarang seluruh output dibaca dulu sebelum dipotong 2 MiB); exit 1 bisa menyamarkan node tanpa ForceCommand wrapper (probe `version` di cp-health/detect); pesan "semua node gagal" dipotong 200 karakter — lampirkan error per node saat wiring CLI; komentar untuk `# type: ignore` pada sort key.
Follow-up wrapper: output wrapper mentah (tanpa redaksi, hanya dibatasi baris) — `platform/rhosp.py` WAJIB melewatkannya ke `normalize`; TOCTOU symlink (hardening fd+inode nanti); verifikasi `sshd -t` di RHEL 9 (OpenSSH 8.7) dan path log per service di lab; jalankan shellcheck di CI.
Follow-up M2: validasi pola nama node/service (mis. `[A-Za-z0-9._-]+`) atau ganti `|` saat `ostack logs` dihubungkan; `ostack logs` wajib memanggil `validate_req_id` sebelum `matches_req_id`; `redact.py` tidak mengenali `＝` (U+FF1D) sebagai pemisah kunci; offset menit tidak valid (`+0260`) diterima; redaksi `transport_url` hanya menutup password (user/host tetap tampil).
Follow-up: guard HTTP-level `check_http_method` pada session; limit paging `servers()`;
strip sekuens CSI utuh di output; helper `set_actions` di fake cloud; persempit `_quiet_sdk`
ke `RemovedFieldWarning`; pindahkan `pick` ke modul bersama (mis. `api/fields.py`); tipe
`Sequence[str]` di `_show_list`/`_show_record`; setter fixture di `FakeNetwork` (ganti tulis langsung `_ports`); limit paging `volumes()` sebelum
`all_projects`; `_bool()` volume menerima integer 0/1; dedup `attached_to` untuk multiattach;
`info quota <PROJECT_ID>` tidak memverifikasi project (Nova/Cinder mengembalikan quota default untuk
ID yang tidak dikenal) — tambah lookup project ketat lewat identity (Keystone) sebagai task terpisah;
verifikasi `network.get_quota(..., details=True)` pada versi openstacksdk RHEL 9/RHOSP 17.1 (TypeError
tidak tertangkap) saat integrasi lab, atau catat versi minimum openstacksdk; tolak float NaN/Infinity di
`_scalar` quota (JSON tidak valid).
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
- M1: `ostack info hypervisor [ID]` dan `ostack info service [ID]` (compute)
- M1: `ostack info agent [ID]` dan `ostack info port [ID|nama]` (network)
- M1: `ostack info volume [ID|nama]` (block storage)
- M1: `ostack info quota [PROJECT_ID]` (compute + network + block storage)
- M2: `normalize.py` — parser log oslo.log RHOSP + validasi `--req-id`/`--since`
- M2: `node-wrapper/ostack-node-wrapper.sh` (ForceCommand) — protokol, validasi input, perintah log + cek non-root
- M2: `platform/base.py` + `platform/rhosp.py` — transport ssh ke node-wrapper dan pengambilan log ternormalisasi
- M2: perbaikan bypass redaksi karakter kontrol di `normalize` + CLI `ostack logs` (RHOSP)
- M2: perbaikan bypass redaksi escape sequence di `normalize._clean` + pemotongan record sebelum format di `ostack logs`
- M2: tutup sisa bypass redaksi (C1 8-bit, backspace, karakter tak terlihat printable, kunci berprefiks alfanumerik)
- M2: `ostack node <NODE> <CHECK>` — cek node whitelisted (uptime/df/free) lewat node-wrapper (RHOSP)
- M2: `redact_obj`/`--json` — redaksi kunci dict yang ditempeli prefiks tanpa pemisah (`NovaPassword`, `DbRootPassword`, `MetadataSecret`)
- M2: `redact_obj` — normalisasi nama kunci (karakter tak terlihat/kontrol) + kunci `credential(s)`/`cookie(s)`
- M2: `redact_obj` — normalisasi kompatibilitas (NFKD) nama kunci: fullwidth/huruf matematis/aksen precomposed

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
2026-11-28 | M1: info hypervisor + info service (compute) | sukses tanpa putaran perbaikan (tester PASS, 1033 test, ruff/bandit bersih; reviewer APPROVE dengan 3 temuan LOW jadi follow-up) | M1: ostack info hypervisor and ostack info service (compute)
2026-11-28 | M1: info agent + info port (network) | sukses tanpa putaran perbaikan (tester PASS, 1109 test, ruff/bandit bersih; reviewer APPROVE dengan 2 temuan LOW + 2 Info; contoh README diperbaiki, sisanya follow-up) | M1: ostack info agent and ostack info port (network)
2026-11-28 | M1: info volume (block storage) | sukses tanpa putaran perbaikan (tester PASS, 1168 test, ruff/bandit bersih; reviewer APPROVE dengan 3 temuan LOW + 2 Info jadi follow-up) | M1: ostack info volume (block storage)
2026-11-28 | M1: info quota (compute + network + block storage) | sukses setelah 1 putaran perbaikan (reviewer APPROVE dengan 2 temuan MEDIUM: tabel melebar oleh pesan error panjang, project ID tidak diverifikasi; keduanya diperbaiki/didokumentasikan), 1258 test, ruff/bandit bersih, reviewer APPROVE ulang (1 LOW jadi follow-up) | M1: ostack info quota
2026-11-28 | M2: normalize.py parser oslo.log RHOSP + validasi --req-id/--since | sukses setelah 2 putaran perbaikan (reviewer APPROVE dengan temuan LOW: karakter kontrol memecah rahasia sehingga sebagian bocor, helper privat diimpor, format_record tanpa pemotongan; tester FAIL: karakter pemisah Unicode/kontrol yang dianggap whitespace masih memecah rahasia; semua diperbaiki), 1429 test, ruff/bandit bersih, reviewer APPROVE ulang (2 LOW + 1 Info jadi follow-up) | M2: normalize.py — RHOSP oslo.log parser + --req-id/--since validation
2026-11-28 | M2: node-wrapper ForceCommand script | sukses setelah 1 putaran perbaikan (reviewer REJECT: `PermitUserEnvironment` tidak valid di blok `Match`, hardening `bash -p` tidak diuji; plus 5 temuan LOW: klaim authorized_keys salah, ACL terlalu luas, `df` bisa hang, TOCTOU dan output mentah dicatat), 1590 test, ruff/bandit bersih, reviewer APPROVE ulang | M2: node-wrapper ForceCommand script
2026-11-28 | M2: platform/base.py + platform/rhosp.py (adapter ssh RHOSP, fetch_logs) | sukses setelah 1 putaran perbaikan (tester FAIL: `splitlines()` memecah rahasia pada \x0b/\u2028 dll sehingga lolos redaksi, `ssh_argv` menerima nama perintah bebas; keduanya diperbaiki), 1691 test, ruff/bandit bersih, reviewer APPROVE (2 LOW + 2 Info jadi follow-up); bug redaksi karakter kontrol di normalize.py (kode lama) dicatat sebagai follow-up prioritas tinggi | M2: platform/base.py + platform/rhosp.py — RHOSP ssh adapter with normalized log fetching
2026-11-28 | M2: perbaikan bypass redaksi karakter kontrol + wiring `ostack logs` | sukses setelah 1 putaran perbaikan (tester FAIL: regresi kebocoran token header Authorization bila karakter kontrol di/sesudah kata skema; diperbaiki dengan union mask multi-varian `redact.mask_text` + test fuzz), 2048 test, ruff/bandit bersih, tester PASS (fuzz 478k kasus, 0 regresi vs HEAD), reviewer APPROVE (1 MEDIUM escape-sequence pra-eksisting + 4 LOW/Info jadi follow-up) | M2: fix control-char redaction bypass in normalize + wire up ostack logs
2026-11-28 | M2: perbaikan bypass redaksi escape sequence + pemotongan record `ostack logs` | sukses setelah 3 putaran perbaikan (escape 2-byte Fp/Fs menempel ke kunci; karakter tersembunyi sesudah ESC; nF tanpa byte final `\x1b(\x1b[0m` — semua diperbaiki, fail-closed dengan withhold), 2580 test, ruff/bandit bersih, tester PASS (fuzz 382k kasus, 0 regresi vs HEAD, kebocoran 110503→3422 di kategori di luar scope), reviewer APPROVE (2 LOW + nit/info jadi follow-up) | M2: fix escape-sequence redaction bypass in normalize._clean + trim records in ostack logs
2026-11-28 | M2: tutup sisa bypass redaksi (C1 8-bit, backspace, karakter tak terlihat, kunci berprefiks) | sukses setelah 2 putaran perbaikan (tester: Variation Selectors Supplement U+E0100–E01EF dan prefiks non-ASCII bocor; reviewer REJECT: DCS/SOS/PM/APC 8-bit bocor; semua diperbaiki), 3298 test, ruff/bandit bersih, tester PASS, reviewer APPROVE (gap `redact_obj` kunci menempel dicatat PRIORITAS TINGGI sebelum RHOSO) | M2: close remaining redaction bypasses (C1 8-bit, backspace, invisible printables, prefixed keys)
2026-11-28 | M2: `ostack node <NODE> <CHECK>` (uptime/df/free via node-wrapper, RHOSP) | sukses tanpa putaran perbaikan (tester PASS, 3393 test, ruff/bandit bersih; reviewer APPROVE dengan 1 LOW + 3 nit jadi follow-up; test sinkronisasi check ada di `tests/test_platform_rhosp.py`) | M2: ostack node <NODE> <CHECK> — whitelisted node checks via node-wrapper (RHOSP)
2026-11-28 | M2: redaksi kunci dict menempel di `redact_obj`/`--json` | sukses tanpa putaran perbaikan (tester PASS, 3588 test, ruff/bandit bersih; reviewer APPROVE, pengecualian `NON_SENSITIVE_FLAG_KEYS` disetujui; 1 MEDIUM pra-eksisting (kunci dengan karakter tak terlihat) + 2 LOW jadi follow-up prasyarat cp-health/RHOSO) | M2: redact glued-prefix dict keys in redact_obj (--json)
2026-11-28 | M2: normalisasi nama kunci `redact_obj` + kunci credential(s)/cookie(s) | sukses tanpa putaran perbaikan wajib (tester PASS, reviewer APPROVE; 3 temuan LOW reviewer — `cookies?`, kategori Cs + U+2800, escape `\uXXXX` di test — langsung dilipat; NFKC/fullwidth dicatat sebagai celah sebelum cp-health), 3642 test, ruff/bandit bersih | M2: redact_obj key-name normalization (invisible/control chars) + credential(s)/cookie(s) keys
2026-11-28 | M2: redact_obj normalisasi NFKD nama kunci (fullwidth/kompatibilitas) | sukses setelah 2 putaran perbaikan (tester FAIL: test performa flaky saat CPU penuh, aksen precomposed lolos karena NFKC menggabung ulang → diganti NFKD; lalu test positif aksen ternyata belum ditulis → ditambahkan dan terbukti gagal bila kembali ke NFKC), 3695 test, ruff/bandit bersih, reviewer APPROVE (2 LOW + 2 Info jadi follow-up) | M2: redact_obj NFKD key-name normalization (fullwidth/compatibility)

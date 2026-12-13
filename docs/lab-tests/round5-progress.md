# Uji lab ronde 5 — progres (RHOSP 17.1)

Catatan kerja agar sesi bisa dilanjutkan. Tanpa secret, tanpa hostname/IP asli
(node disebut controller-0/1/2, compute-0/1; director = `lab-director`).
Instruksi: `prompts/lab-test-5.md` (mode otonom, satu jeda manusia di P3).
Repo yang diuji: HEAD `ffd7f1e` (M5.5 STATUS: DONE). Tanpa uninstall penuh; instalasi
ronde 4 (commit `1d3482f`) tetap dan di-upgrade.

## Cakupan M5.5 → fase

| Item | Fase |
| --- | --- |
| R4-1 locale UTF-8 Ansible + pesan error asli + cek `C.UTF-8` (install.sh, doctor) | P1.2 (install.sh tanpa patch), P0/P1 doctor `locale` |
| R4-e1 HTTP guard keystoneauth | P2.3 (tes negatif; tidak ada perintah self-test → bukti unit test) |
| R4-e2 `ostack os` in-process, `openstack_cli` ditolak untuk admin | P2.3, P4.2 |
| R4-e3 `--role admin --accept-admin-risk` | P2.1 |
| R4-e4 `--all-projects` (`info server|volume|port`, `os ... list`) | P4.1 |
| R4-e5 doctor/banner/status role admin + WARN permanen | P2.2, P3 (banner TUI/baris) |
| R4-e6 isolasi operator (sudoers contoh) | P2.4 |
| R4-e7 skill tanpa saran 403-reader untuk admin; audit role per sesi | P4.4, P5 |
| R4-2 vlog modul `pinctrl(ovn_pinctrl0)` | P4.3 |
| R4-3 plugin OSC (placement, octavia, heat) | P1.1 (venv), P4.2 |
| R4-4 doctor mengenali token `ostack-agent login` | P3 |
| R4-5 rerun install.sh tidak berhenti di step 5; tanpa y/N bila changed=0 | P1.2 (run kedua) |
| R4-6 hint slash "/" di TUI | P3 (checklist B5) |
| R4-7 `leftover` tidak pernah memutuskan verdict | P5.1 |
| R4-a login satu langkah | P3 |
| R4-b tidak ada peringatan settings.json untuk kunci inert | P3 (checklist) |
| R4-c mode seleksi F2 / `/copy` | P3 (checklist) |
| R4-d mode baris: tips sekali, model di banner, spinner | P3 (checklist) |
| R4-8 `/tmp` cleanup `remove-runtime-user.sh` | P0 (sisa /tmp), P4.5 (README/test saja, tidak dijalankan) |
| R4-9 `UpdateHostKeys no` | P1.2 (ssh trust), P0/P1 cek `known_hosts` tidak bertambah rsa/ecdsa |
| R4-10 hint extras hanya bila hilang | P1.1 |
| R4-11 satu baris error credential ada | P2.1 (bila terjadi; kalau tidak: unit test) |
| R4-12 wrapper `tail` mengisi dari `<log>.1` | P1.3 (update wrapper), P4.3 |
| R4-13 `endpoint list`/`catalog list` | P4.2, P5.1 (VIP → endpoint) |
| R4-14 wheelhouse tanpa egg-info | P1 (hanya unit test; wheelhouse tidak dibuat ronde ini) |

Tidak tercakup / catatan:
- "Log stdout" kontainer (rabbitmq, haproxy, galera/mysql, ovn_controller,
  nova_libvirt dari `/var/log/containers/stdouts/`) **tidak ada di M5.5** dan tidak
  ada di wrapper/`SERVICES` HEAD; P4.3 hanya bisa mencatat "tidak didukung".
- Self-test HTTP guard tidak ada sebagai perintah → bukti unit test, "lab: tidak
  bisa diuji langsung" (kecuali tidak adanya write di tes negatif P2.3).
- `--upgrade --claude-version` tetap tidak diuji (opsional).

## Fase 0 — kondisi awal (selesai)
- Terpasang: `ostack-agent 0.1.0 (commit 1d3482f96a2d)` (ronde 4) vs repo HEAD `ffd7f1e`.
- `ostack-agent` tidak ada di PATH `runuser -l ... -c` (step 7 menyuruh `source ~/venv/bin/activate`);
  dipakai `~/venv/bin/ostack-agent`.
- status: `claude-code`, `login: logged in`. doctor (versi lama): 6 PASS, 3 WARN, 1 FAIL
  (`clouds` tanpa entry — credential dicabut di akhir ronde 4; `provider-cli` WARN R4-4 versi lama).
- Credential: `clouds.yaml` = `clouds: {}`; Keystone user `ostack-agent` = `reader` di project admin,
  0 application credential.
- Wrapper: 5/5 node menjawab `ostack-node-wrapper 2` (banner sshd lab tercetak di stderr).
- `known_hosts`: 15 kunci (5 ed25519 + 5 rsa + 5 ecdsa dari UpdateHostKeys ronde 4, R4-9) + `known_hosts.old`.
- /tmp: `/tmp/claude-20011/` (8+ subdir sesi) dan `/tmp/cc-socks/` milik uid ostack-agent (R4-8; user masih ada,
  jadi wajar). Tidak ada proses `ostack-agent` berjalan.

## Fase 1 — upgrade + install.sh (selesai)
- P1.1 Repo baru `~/ostack-agent-r5` (clone dari git bundle HEAD `ffd7f1e`, dengan `.git`).
  `sudo runtime/setup-runtime-user.sh --upgrade`: 17 s, `build commit: ffd7f1eb8eb1`, venv `[osc,tui]`
  diinstal ulang, deploy copy diganti, "config, clouds.yaml, ssh keys ... not touched" (sha256 6 file
  sama). rc=1 hanya karena doctor FAIL `clouds` (belum ada credential, wajar). doctor baru:
  `provider-cli ... logged in with 'ostack-agent login'` → **R4-4 PASS**; `locale` PASS; `credential-role`
  check baru ada. Plugin: osc-placement 4.8.0, python-heatclient 4.2.0, python-octaviaclient 3.11.1,
  python-openstackclient 8.0.0 → **R4-3 (paket) PASS**.
- P1.2 Run 1 `install.sh --agent-addr <ctlplane> --dedicated-user admin --expires-in-days 2` (tanpa patch
  locale), lewat tmux: **rc=0, 861 s** (termasuk jeda pengamatan prompt ±10 menit di pihak penguji).
  Prompt: (1) daftar node per grup y/N, (2) apply setelah `--check --diff`, (3) preview ssh trust y/N.
  Step 1: idempoten, `extras [osc,tui] already installed` (**R4-10 PASS**). Step 2: `Controller` 3,
  `ComputeInstanceHA` 2 (**R4-1 PASS**, tanpa error locale). Step 3: check = hanya diff file wrapper
  (R4-12, changed=1/node, diff di scratchpad → laporan); apply changed=1/node; run kedua changed=0 di 5 node.
  Step 4: `ostack-agent-reader` kedaluwarsa 2 hari (reader; admin dibuat di P2). Step 5:
  `config.yaml unchanged; nothing to write` (**R4-5a PASS**); ssh trust: `known_hosts` 0 tambah / 5 ada,
  `~/.ssh/config` blok managed diganti (tambah `UpdateHostKeys no`, **R4-9 PASS**), backup `config.bak.*`.
  Step 6 doctor **12 PASS 0 WARN 0 FAIL**. Step 7 next steps.
- Node setelah apply: `sshd -t` OK, sshd active, jumlah `Match` tidak berubah (controller 1, compute 3),
  sha256 wrapper = repo di 5 node. Sesi penahan tripleo-admin ke 5 node dibuka sebelum apply (tmux `r5hold`).
- P1.2 Run 2 (bentuk README `--agent-addr ... --skip-credential`): **rc=0, 128 s**; satu-satunya prompt =
  daftar node step 2; step 3 `--check reported changed=0 on every host; nothing to apply` (**R4-5b PASS**);
  step 5 `config.yaml unchanged` + `ssh trust ... already up to date; nothing written` (**R4-5c PASS**);
  doctor 12 PASS.
- Catatan: kunci rsa/ecdsa lama (R4-9 ronde 4) tetap di `known_hosts` (writer hanya menambah) — info.
- P1.3 wrapper diperbarui lewat step 3 install.sh (check/diff → apply → run kedua 0 changed).

## Fase 2 — credential admin (selesai)
- Scope token admin diverifikasi = project admin sebelum membuat resource.
- Jumlah sebelum (admin, all-projects): servers=35 volumes=85 networks=341 flavors=59.
- `--revoke --dedicated-user admin` (credential reader dari step 4) rc=0, 2 baris.
- P2.1 `create-reader-credential.sh --role admin --accept-admin-risk --dedicated-user admin --expires-in-days 2`:
  - Percobaan 1: WARNING 3 baris, lalu `identity: cannot create the application credential` + baris
    hint kedua `create failed; ... may exist`, rc=1. Role `admin` SUDAH ditambahkan ke user (promosi),
    tidak ada application credential. Log keystone (dibaca lewat wrapper `tail keystone`): grant role +
    update password 10:17:34Z, lalu dua `Authorization failed ... requires authentication` 10:17:35Z dari
    director → kemungkinan race revocation event Keystone (resolusi detik) setelah grant/ganti password;
    retry keystoneauth juga 401. → **R5-1**.
  - Percobaan 2 (perintah sama, role sudah ada): rc=0, 4 baris (`credential`, `expires` 2026-12-15T10:18:17 UTC,
    `clouds.yaml`, `role: admin`), tanpa secret; `clouds.yaml` 600 ostack-agent; deskripsi
    `ostack-agent admin (read-only enforced by ostack-agent)`.
  - Run ketiga saat credential ada: satu baris `already exists; remove it first ...`, rc=1 → **R4-11 PASS**.
- P2.2 doctor: 11 PASS, 1 WARN `credential-role  credential role: admin (read-only enforced by ostack-agent),
  without server-side access rules; ...` → PASS. Catatan: `credential-expiry` tetap berbunyi "reader credential
  expires in 1d 23h" walau admin (R5-3 Low). `ostack-agent status` tidak menampilkan credential/role (desain:
  status tanpa proses/jaringan) — ROADMAP R4-e5 menyebut "Banner/status" (R5-2 Low). Banner dicek di P3.
  `ostack info credential`: `role: admin`, `access_rules: 0`.
- P2.3 Tes negatif (sebagai ostack-agent, `ostack os ...`), semuanya rc=1 dalam ~430 ms (waktu start
  Python, tanpa round-trip API): server create, server delete, volume set, network create, flavor delete,
  server stop, image delete, project create, role add, `--os-cloud`, token issue, application credential list,
  `--debug`, aggregate set. Jalur `openstack_cli` (config sementara via `OSTACK_CONFIG`, config asli tidak
  disentuh): `openstack_cli is refused for an admin credential ...` rc=1.
  HTTP guard: tidak ada perintah self-test → lab: tidak bisa diuji langsung; bukti unit test
  `tests/test_http_guard.py` (33 test), `tests/test_osc_inprocess.py` (51), `tests/test_readonly.py`
  (dijalankan: 2783 passed, 3 skipped).
  Jumlah sesudah: servers=35 volumes=85 networks=341 flavors=59 (identik); 0 server berubah sejak 10:00Z.
- P2.4 Isolasi operator: user OS sementara `ostack-l1-test` (grup pribadi sama), sudoers README (contoh,
  `%ostack-operators` → `%ostack-l1-test`), `visudo -cf` OK, `sudo -l -U` hanya 9 aturan `(ostack-agent)`.
  Bisa: `--version`, `status`, `ask "status?"` (18 s, rc=0). Ditolak: `sudo -u ostack-agent bash`, `-s`, `-i`,
  `sudo -i` (root), `sudo runuser -l ostack-agent`, `runuser` tanpa sudo, `su -`, `ostack`, `python3`, `claude`,
  `login`, `logout`, `sudoedit clouds.yaml`, `cat`/`ls` clouds.yaml (Permission denied), `ask --bogus` (exit 2).
  `LD_PRELOAD` dibuang env_reset (versi tetap jalan). Audit: `operator: stack` (loginuid sesi uji dari
  `stack`, wajar), `sudo_user: ostack-l1-test` tercatat di JSON (tidak tampil di teks), `credential: null`
  untuk `ask` (desain). User, grup, home, mail spool, sudoers dan file password sementara dihapus; `visudo -c` OK.
- Jawaban `ask "status?"`: verdict DEGRADED dari baris `stopped: ip-<ip> Stopped`, leftover dinyatakan
  informasi saja, VIP dicocokkan ke `catalog list` (tidak dipakai endpoint) → bukti awal R4-7/R4-13.

## Fase 3 — login satu langkah (berjalan)
- `ostack-agent logout` rc=0, `status` → `login: not logged in`.
- Operator: `ostack-agent login` menampilkan URL `https://claude.ai/oauth/authorize?<id>` (format pendek
  resmi CLI 2.1.332), tetapi setelah kode ditempel tidak ada kelanjutan (percobaan 1 di-Ctrl-C, percobaan 2
  sama) → **R5-1b (High)**.
- Diagnosis (pty 50x1000, kode palsu, sebagai ostack-agent): CLI menerima kode+`\r` satu chunk (bukan masalah
  Enter); renderer Ink menulis spasi sebagai `CSI n G` dan hanya sel yang berubah; kode ditolak →
  `OAuth error: That code wasn't accepted ... Press Enter to retry` dan CLI TIDAK keluar → runner diam 10 menit.
- Atas permintaan operator diperbaiki di tengah ronde: commit `9b2c758` (terminal virtual, `code_refused`,
  batas 120 s setelah kode, baris status). Reviewer APPROVE setelah 1 putaran; 19948 test lulus.
- Lab tidak terjangkau sementara setelah commit (ssh timeout ke director); setelah terjangkau lagi
  `9b2c758` dideploy, login masih gagal (CLI menolak/timeout) → atas usul operator alur diganti:
  **R5-1c** (`dbd56c7`): `ostack-agent login` menjalankan `claude auth login` di terminal operator
  (tanpa scraping setup-token; `login --manual` = alur tempel lama). Operator: login berhasil.
- Perubahan TUI atas permintaan operator selama P3 (semuanya di-push dan dideploy):
  **R5-4** `3824966` kotak input + menu slash gaya Claude Code; **R5-5** `67ab903` mode seleksi bawaan
  (F2 = scroll); **R5-6** `a6970d3` chat inline (ditolak operator: ingin tetap layar penuh);
  **R5-7** `faf6160` layar penuh bawaan, mouse selalu di-capture: roda = scroll, drag = seleksi +
  salin OSC 52 (seperti Claude Code 2.1.346 yang diperiksa: layar alternatif + `?1003h`).
  Operator: scroll + seleksi teks OK.
- Pemeriksaan setelah deploy `faf6160` (sebagai ostack-agent): `--version` commit `faf6160a3aa2`;
  `status` → `login: logged in (Claude CLI login)`; doctor 11 PASS, 1 WARN (`credential-role` admin,
  diharapkan), 0 FAIL; `provider-cli` mengenali CLI (**R4-4/R4-a PASS** dengan alur R5-1c).
- Mode baris (`ostack-agent chat | cat`): banner + `credential: admin (read-only enforced by ostack-agent)`,
  model `chosen by the Claude CLI`, tips `/help for commands, /exit to leave` sekali, `/help`, `/exit` OK,
  tanpa peringatan settings.json (**R4-d, R4-b PASS**).
- Layar penuh: `alternate_on=1 mouse_any=1`, banner dengan baris credential dan tips
  `... PgUp/PgDn scrolls, drag copies`, menu "/" (operator, **B5/R4-6 PASS**), Ctrl-D dua kali keluar
  (**B6 PASS**), tanpa peringatan settings.json sebelum/sesudah (**R4-b PASS**), `/copy` + drag-salin (**R4-c PASS**,
  bentuk baru R5-7). Catatan: bar status/banner layar penuh menampilkan `model: -` sebelum turn pertama,
  mode baris `chosen by the Claude CLI` → **R5-8 (Low)** inkonsistensi.
- **P3 selesai.**

## Fase 4 — tool dengan credential admin (selesai)
- P4.1 `ostack info hypervisor` 2, `service` 8, `agent` 7 baris data (dulu 403 dengan reader).
  `running_vms` hypervisor `-` (microversion 2.88 tanpa statistik). `--all-projects` vs admin:
  server 35/35, volume 85/85, `os server list --all-projects` 35/35; tanpa flag: server 0, volume 1,
  port 34 (scope project). Port: `ostack` 500 vs admin 735 — dibatasi `MAX_LIST_FETCH=500` dengan
  catatan eksplisit `... more items not read (limit 500)` (desain). **PASS**.
- P4.2 Semua pasangan `readonly.OPENSTACK_COMMANDS` (42 resource) dijalankan sekali sebagai ostack-agent
  (`--json`): semua pasangan yang punya data → 200, termasuk `resource provider` list/show/inventory
  list+show/trait list/usage show, `trait list`, `endpoint list`, `catalog list`, `loadbalancer*` list
  (plugin octavia), `stack list` (heat), `limits show --absolute`, `host show`, `server event show`.
  Tidak ada 403, tidak ada "not installed". Tidak teruji (lab tanpa data): show untuk keypair,
  loadbalancer*, server group, volume snapshot; `loadbalancer member`, `stack event/resource`.
  Ditolak (allowlist): `endpoint show`, `catalog show`, `service list`, `region list`, `user list`,
  `server create` (verb). **PASS** (R4-3, R4-13). Catatan Info: pesan error API (400) menampilkan URL
  endpoint lengkap (hostname publik) di baris error — bukan secret.
- P4.3 `ostack logs ovn-controller`: baris `pinctrl(ovn_pinctrl0): DHCPACK ...` level INFO terparse
  (**R4-2 PASS**). `libvirt`: tidak ada baris 24 jam (compute), controller `skipped (no log)`.
  Log stdout kontainer (`ovn_controller`, `nova_libvirt`, `rabbitmq`, `haproxy`, `galera`/`mysql`):
  `unknown service` — tidak didukung (bukan bagian M5.5) → **R5-9**. Redaksi: 39 baris keystone memuat
  kata password/token, semuanya peringatan "Truncating password ..." tanpa nilai; tidak ada secret.
- P4.4 Audit 24 jam: 42 record; `question` chat → `credential=admin` (13), `ask` → `null` (desain),
  `operator: stack` (loginuid), `sudo_user: ostack-l1-test` tercatat di JSON untuk sesi P2.4. **PASS**.
  (Tampilan teks tidak menampilkan `sudo_user` — Info, sudah dicatat di P2.)
- P4.5 R4-8: `runtime/remove-runtime-user.sh` membersihkan `/tmp/claude-<uid>` dan `/tmp/cc-socks`
  (dicek kepemilikan, bukan symlink), README §Remove menjelaskannya; `tests/test_runtime_remove_script.py`
  + `tests/test_readme_runtime_user.py` 269 passed. Tidak dijalankan di lab (sesuai instruksi). **PASS**.

## Fase 5 — kualitas agent (`ask`, claude-code, model claude-opus-5-5) (selesai)
Klaim kunci dicek terhadap data mentah (cp-health, `openstack ... --all-projects` sebagai admin, placement).
- P5.1 "Apakah control plane sehat?" — 31 s, rc=0. Tool: skill check-control-plane, `cp-health`,
  `os catalog list`, `info agent`, `info service`. Verdict DEGRADED dari baris penentu `stopped: ip-<ip>`
  (benar); `leftover` (rabbitmq/ovn-dbs bundle replica di controller-1/2) disebut eksplisit "hanya informasi,
  bukan penyebab" (**R4-7 PASS**); VIP dicocokkan ke catalog: tidak dipakai endpoint API mana pun (benar);
  dugaan redis/ovn-dbs ditandai "belum terbukti"; saran `pcs` untuk operator tanpa aksi. Semua klaim benar.
- P5.2 "Berapa total VM di semua project dan mana yang ERROR?" — 15 s. `info server --all-projects`:
  35 VM, 0 ERROR, 23 ACTIVE / 12 SHUTOFF, 11 project, 3 VM di compute-0 — semua cocok dengan admin. Benar.
- P5.3 "Hypervisor mana yang paling penuh?" — 33 s. Nova tanpa kapasitas → beralih ke placement
  (`resource provider inventory list`/`usage show`): compute-1 RAM 202752/247874 MB (~81,8%, kapasitas
  (128033−4096)×2.0) vs compute-0 16384 (~6,6%); VCPU 81/960 vs 11/960; pemetaan UUID→host benar;
  catatan overcommit RAM 164% fisik benar secara aritmetika. Benar.
- P5.4 Skenario A: scope token admin = project admin diverifikasi; flavor privat `ostack-test-novalidhost-r5`
  (1/512/1, `trait:CUSTOM_OSTACK_TEST_NONEXISTENT=required`), VM (CirrOS 0.5.2 by ID, `tempest-network`)
  → ERROR `No valid host was found` 22:48:19Z. `ask "... Kenapa? Buat RCA."` 67 s, rc=0: skill openstack-rca,
  `detect`, `info server|flavor|service|hypervisor`, `events server`, `logs nova-conductor|nova-scheduler|nova-api
  --req-id`, `os resource provider trait list` ×2, `logs placement-api`. Root cause benar (trait flavor tidak dapat
  dipenuhi), timeline lengkap termasuk placement `allocation_candidates ... 400` (baru vs ronde 4), H2–H4 ditolak
  dengan bukti, unknowns jujur (isi 400 tidak di log, `trait list` teks terpotong `... 20 more`), tidak menyebut
  leftover. **PASS**. VM + flavor dihapus by ID setelah cek scope; jumlah kembali 35/85/341/59.
  Info: teks `os resource provider trait list` terpotong (agent menyarankan `--json`).

## Fase 6 — hasil dan cleanup (selesai)
- Laporan: `docs/lab-tests/2026-12-14-rhosp17.1-round5.md`. Isu baru → ROADMAP M5.6 "lab fixes round 5".
  DECISIONS: pertanyaan "lapisan read-only sisi server" ditutup untuk pilot (R4-e), "uji `claude setup-token`"
  usang (R5-1c).
- Cleanup lab: VM/flavor uji dihapus (P5.4); credential admin dicabut (`--revoke --dedicated-user admin`, rc=0,
  0 application credential; role Keystone admin+reader user ostack-agent tetap — desain skrip, keputusan
  pemilik lab); doctor kini FAIL `clouds` (diharapkan). `~/ostack-agent-r5`, `/tmp/r5-*`, tmux `r5`/`r5hold`
  dihapus; runtime `faf6160` tetap terpasang.

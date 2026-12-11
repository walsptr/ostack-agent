# Uji lab ronde 4 — progres (RHOSP 17.1)

Catatan kerja agar sesi bisa dilanjutkan. Tanpa secret, tanpa hostname/IP asli
(node disebut controller-0/1/2, compute-0/1; director = `lab-director`).
Instruksi: `prompts/lab-test-4.md` + tambahan operator (mode otonom P1→P2→P4→P6,
satu jeda untuk login + TUI, lalu P3, sisa P4, P5, P7).

Repo yang diuji: commit `1d3482f` (salinan baru di director `~/ostack-agent-r4`).

## Fase 0 — kondisi awal (selesai)
- Director: user OS `ostack-agent` (uid 20011) ada; venv tanpa `openstack`
  (extra `[osc]` belum), Claude CLI 2.1.337 + login ronde 3; `config.yaml`;
  `clouds.yaml` kosong (`clouds:`); `/var/lib/ostack-agent` TIDAK ada; audit log
  tidak ada; sudoers hanya `osplab`, `stack`, `tripleo-admin` (bukan milik kita);
  `stack` hanya `(root) NOPASSWD: ALL`.
- Salinan ronde 3 milik `stack`: `~/ostack-agent-src`, `~/ostack-agent`,
  `~/.venv/ostack`, `~/id_ed25519_ostack_ro.pub` (usulan hapus di P7, jangan dihapus).
- Keystone: user `ostack-agent` (reader pada project admin), 0 application credential.
  Tidak ada server/flavor/project `ostack*`.
- Node: 5 node punya `ostack-ro`, wrapper, satu blok `Match User ostack-ro`
  bermarker (terakhir). controller-0/1/2 dan compute-0 masih punya komentar manual
  lama di atas `# BEGIN` (kasus R3-5). compute-0 juga punya `Match User veeamvsa`
  dan `Match User root` (TIDAK boleh berubah) dan sudoers `ostack-ro`;
  compute-1 tanpa sudoers `ostack-ro` (koreksi setelah P1: KEDUA compute punya blok
  `Match User veeamvsa` + `Match User root`). Controller juga punya sudoers `ostack-ro`.
- `sshd -T -C user=root,host=agent,addr=192.0.2.10 | sort`: md5 controller
  `0172bc805ec8`, compute `960bedc732e7` (disimpan di scratchpad lokal, bukan repo).

## Fase 1 — uninstall
(berjalan)
- P1.1 PASS: `create-reader-credential.sh --revoke --dedicated-user admin` dengan
  `overcloudrc` (OS_CLOUD terset, TANPA `env -u OS_CLOUD`, tanpa sudoers sementara):
  rc=0, 2 baris (nama credential, path clouds.yaml), tanpa secret → R3-6/R3-8 FIXED (jalur revoke).
- P1.2 percobaan 1: `remove-runtime-user.sh` menolak dengan benar (rc=1, "processes of
  ostack-agent are running; ... nothing was changed") karena ada sesi
  `runuser -l ostack-agent` di pts/0 yang dibuka 04:51 (bukan oleh agent; kemungkinan
  operator). Proses tidak dimatikan. Lanjut P1.3 (independen), P1.2 dicoba lagi sesudahnya.
- Catatan sisa: `/tmp/cc-socks`, `/tmp/claude-20011` (milik uid 20011, dibuat Claude CLI)
  dan `/var/spool/mail/ostack-agent` — dicek lagi setelah userdel.
- P1.3 `uninstall.yml --check --diff` controller-0 (22,6 s) dan compute-0 (17,2 s):
  diff hanya baris ostack (file kunci, komentar manual lama, blok bermarker, sudoers,
  wrapper, ACL 190 path di controller-0, home + user `ostack-ro`). R3-7: check < 30 s
  (ronde 3 > 10 menit). Diff tersimpan di scratchpad (masuk laporan).
- P1.3 apply (serial 1, sesi tripleo-admin tertahan ke 5 node): Controller 1m08s,
  changed=12 per node; ComputeInstanceHA 35 s, compute-0 changed=12, compute-1 changed=10.
  Tugas "Compare global sshd settings of root" dan "Verify ... no longer gets the forced
  command" ok. `sshd -t` OK, sshd active di 5 node.
- P1.4 PASS (node): 5 node tanpa user/home `ostack-ro`, wrapper, kunci, sudoers
  `ostack-ro`, baris ostack di sshd_config, ACL (nama maupun uid numerik).
  `sshd -T -C user=root,...` identik dengan sebelum di 5 node. Blok veeamvsa/root di
  compute: diff backup terbaru vs sekarang hanya blok ostack. R3-5 FIXED (komentar lama
  terhapus di 4 node). Sisa (sesuai desain): backup `/etc/ssh/sshd_config.*~`, direktori
  kosong `/etc/ssh/authorized_keys/`.
- P1.2 percobaan 2: sesi `runuser -l ostack-agent` di pts/0 (dari login `stack` 04:51,
  bukan agent) masih terbuka → BERHENTI, menunggu operator menutup sesi itu.
- P1.2 percobaan 3: operator mengizinkan mengakhiri PID 550609; saat `kill -TERM` proses
  sudah tidak ada (sesi sudah ditutup), tidak ada proses lain milik `ostack-agent`.
  `remove-runtime-user.sh` (jawaban `ostack-agent` lewat stdin): rc=0, ringkasan jelas,
  user + grup + home + mail spool terhapus, `/var/lib/ostack-agent` tidak ada.
  PASS — termasuk penolakan saat ada sesi aktif (perilaku aman).
  Sisa: `/tmp/claude-20011/` dan `/tmp/cc-socks/` milik uid yatim 20011 (dibuat Claude CLI)
  → isu R4 (skrip tidak membersihkan/menyebutnya). Noise `sss_cache` "DB version too old"
  dari userdel = kondisi SSSD lab, bukan isu ostack-agent.
- Fase 1 SELESAI. Keystone user `ostack-agent` tetap (sesuai README).

## Fase 2 — install.sh bersih
- Repo `~/ostack-agent-r4` (clone bersih `1d3482f`, dengan `.git` untuk BUILD_COMMIT).
- Run 1: `install.sh --agent-addr <ctlplane director> --dedicated-user admin --expires-in-days 2`
  (overcloudrc di-source), dijalankan lewat pty; setiap prompt y/N ditinjau dulu.
- Run 1 hasil: rc=1 setelah 46 s. Step 1 PASS: user dibuat, deploy copy, `build commit:
  1d3482f96a2d`, venv dengan `[osc,tui]`, kunci ssh baru, `/var/lib/ostack-agent/ostack-ro.pub`
  (root:root 0644), Claude CLI terpasang online sebagai ostack-agent (stable, versi 2.1.332),
  cek isolasi OK. Noise: pip 21.2.3 DEPRECATION/WARNING, `sss_cache` (lab).
  Step 2 GAGAL: `ERROR: Ansible requires the locale encoding to be UTF-8; Detected None.` →
  `install: ansible-inventory --graph failed; check the inventory file` (pesan menyesatkan).
- **R4-1 (High)**: `install.sh`, `write-agent-config.sh`, `write-agent-ssh-trust.sh` men-set
  `export LC_ALL=C`; ansible-core 2.14 (RHEL 9 director) menolak locale non-UTF-8 →
  langkah 2, 3 dan 5 tidak pernah bisa jalan. Dikonfirmasi: `LC_ALL=C ansible-inventory --graph`
  gagal, `LC_ALL=C.UTF-8` jalan. (Doctor di step 6 sudah memakai `LANG=C.UTF-8`.)
- BERHENTI (butuh keputusan operator). Kondisi: user runtime terpasang (step 1), node belum
  ada wrapper, belum ada credential/config. Tidak perlu rollback.
- Operator memilih opsi C: patch locale sementara HANYA di `~/ostack-agent-r4/runtime`
  (`export LC_ALL=C` → `export LC_ALL=C.UTF-8` di install.sh, write-agent-config.sh,
  write-agent-ssh-trust.sh; diff -u di scratchpad `r4/locale-patch.diff`, masuk laporan).
  Repo dev tidak diubah. P2 tetap FAIL (R4-1); langkah 2–7 = "dengan patch locale sementara".
  Salinan ini TIDAK untuk produksi; hapus di P7 hanya bila operator setuju.
- Run 2 (dari awal, menguji idempotensi step 1) dimulai.
- Run 2 (dengan patch locale) rc=0, 6m15s. Prompt yang muncul: (1) daftar node per grup y/N,
  (2) apply install.yml y/N setelah check, (3) preview config.yaml y/N, (4) preview
  known_hosts + ~/.ssh/config y/N. Semua ditinjau sebelum dijawab y.
  - Step 1 idempoten: user/deploy copy/venv/kunci/CLI "exists; skipped", pubkey "unchanged".
    Catatan: tetap mencetak petunjuk `pip install '...[osc,tui]'` walau extras sudah ada (Low).
  - Step 2: Controller 3 node, ComputeInstanceHA 2 node (benar).
  - Step 3: check diff hanya menambah blok bermarker di akhir (compute: setelah blok
    `Match User root`), changed=7 (ctl)/6 (cmp) di check; apply changed=11 per node,
    failed=0; run kedua changed=0 di 5 node. ssh check playbook di-skip oleh install.sh
    (R3-3 belum teruji lewat install.sh).
  - Step 4: credential `ostack-agent-reader`, expires 2 hari, clouds.yaml; tanpa secret,
    tanpa sudoers sementara, tanpa `env -u OS_CLOUD` → R3-6/R3-8 FIXED.
  - Step 5: log_timezone Asia/Jakarta dari 5 node; config.yaml: platform rhosp,
    cloud overcloud-reader, ssh_user ostack-ro, provider claude-code, 5 node + role benar.
    ssh trust: 5 kunci ed25519 via Ansible slurp (tanpa keyscan/TOFU), blok managed.
  - Step 6 doctor: 9 PASS, 1 WARN (provider-cli belum login — wajar).
  - Step 7 mencetak langkah login.
  - Cek: mode 0700/0600 benar; `ostack-agent --version` = `0.1.0 (commit 1d3482f96a2d)`;
    `openstack 8.0.0` di venv; Claude CLI 2.1.332; auto-update dimatikan lewat env
    `DISABLE_AUTOUPDATER=1` saat launch (settings.json hanya `autoUpdatesChannel: stable`).
  - **R4 (Low)**: setelah doctor, `known_hosts` berisi juga kunci rsa+ecdsa (15 baris) dan
    ada `known_hosts.old`: OpenSSH `UpdateHostKeys` menambah kunci lewat koneksi
    terautentikasi. Bukan TOFU, tapi file tidak lagi persis hasil Ansible. Usul: blok managed
    `UpdateHostKeys no`.
- Run 3 (rerun): `install.sh --agent-addr ... --skip-credential` (bentuk rerun di README).
- Run 3 (rerun `--agent-addr --skip-credential`): aman — step 1 idempoten, check dan apply
  changed=0 di 5 node, run kedua changed=0. Tetapi rc=1 di step 5: preview + prompt y/N
  config dulu, baru kemudian `config.yaml already exists; nothing written (use write --force
  ...)`, `install: step 5 ... failed`, ssh trust dan doctor tidak jalan.
  **R4 (Medium)**: rerun yang wajar gagal setelah ±6 menit; config identik seharusnya
  "unchanged" (atau cek "exists" sebelum preview/prompt), dan install.sh tetap meminta
  y/N apply walau check = 0 changed (Low).
- Run 4 (`--skip-nodes --skip-credential --skip-config`): rc=0, tanpa prompt, doctor
  9 PASS 1 WARN (belum login). Rerun = AMAN (tanpa perubahan ganda), dengan catatan di atas.
- R3-3 FIXED: install.yml tanpa `ostack_skip_ssh_verify` (dari stack, sudoers bawaan) menjalankan cek ssh `version` di 5 node: ok, changed=0. `sshd -T` root setelah install identik dengan awal (5 node).
- Fase 2: FAIL (R4-1 High); langkah 2–7 PASS dengan patch locale sementara.

## Fase 4 — tools (tanpa provider)
- P4.1 isolasi PASS: overcloudrc + home stack ditolak, `sudo -n true` minta password (rc=1),
  ssh `tripleo-admin@<node>` Permission denied (publickey). Catatan: user baru dapat uid 20011
  lagi → `/tmp/claude-20011`, `/tmp/cc-socks` sisa user lama kini "milik" user baru (bagian R4 /tmp).
- P4.2 regresi: detect `rhosp | config`; info server `(no servers)`, flavor/quota/port/volume OK;
  `info service`/`hypervisor` rc=1 "403: not allowed by policy for this credential (reader
  role); ask an operator with admin rights to run it"; `info agent` "(no agents visible; ...
  may be filtered by policy)" → R3-11 FIXED. `node <n> uptime` 5/5 OK, df/free OK; check tak
  dikenal / node tak dikenal ditolak rc=1. logs nova-api/placement/keystone/neutron-server
  `--since 1h`, nova-compute `--node`, `--since 99y`, `--req-id` buruk, service `../..`
  ditolak rc=1. Catatan kecil: urutan pesan stderr kadang tertukar (stdout/stderr).
- P4.4 sumber log baru (compute-1; file ada, ACL ostack-ro ada di libvirt/ dan openvswitch/):
  - libvirt `virtqemud.log`: ada, file saat ini 0 byte (rotasi harian); `.1` format
    `YYYY-MM-DD HH:MM:SS.mmm+0000: pid: warning : ...` cocok dengan `_LIBVIRT_RE`.
    `ostack logs libvirt --since 3d` → "(no matching log lines)" (hanya file saat ini dibaca).
  - ovn-metadata-agent.log: ada, saat ini 0 byte; `.1` format oslo biasa.
  - ovn-controller.log: ada, BERISI baris 24 jam terakhir, tapi `ostack logs ovn-controller`
    → "(no matching log lines)". **R4 (High untuk RCA jaringan)**: baris nyata
    `...Z|14604|pinctrl(ovn_pinctrl0)|INFO|DHCPACK ...` — modul berakhiran `(thread)` ditolak
    `_VLOG_RE` (`[A-Za-z0-9_.\-]+`), baris jadi tanpa timestamp dan terbuang oleh `--since`.
    Semua baris di file saat ini & `.1` berbentuk `pinctrl(...)`.
  - **R4 (Low)**: log bervolume rendah yang dirotasi harian: `tail` hanya membaca file saat ini,
    jadi `--since 3d` kosong tanpa keterangan "file saat ini kosong/terotasi".
  - neutron-server (controller-0) `--since 1h`: OK.
  - `libvirt --req-id` ditolak dengan pesan jelas.
- P4.3 `ostack os` (pass 1, belum ada VM di project admin; hasil mentah di scratchpad
  `r4/ospairs-pass1.out`, tabel lengkap masuk laporan):
  - 200: server/server group/keypair/network agent/volume snapshot list (kosong),
    flavor, image, network, subnet, port, router, floating ip, security group (+rule),
    availability zone, volume, volume type, volume backup list+show, project list+show,
    quota show, limits show --absolute.
  - 403 (pesan jelas, tanpa saran kredensial admin): volume service list, compute service
    list, hypervisor list/show, aggregate list/show, host list/show.
  - 404 karena tidak ada objek: server show/event list/event show, server group show,
    keypair show, network agent show, volume snapshot show (diulang di P5 saat VM ada).
  - GAGAL "ostack: openstack failed (exit 2)": 7 pair placement (resource provider*, trait),
    12 pair loadbalancer*, 3 pair stack*. Penyebab: venv `[osc]` hanya
    python-openstackclient 8.0.0 (+cinderclient, keystoneclient), TANPA osc-placement,
    python-octaviaclient, python-heatclient; layanan placement/octavia/heat ADA di katalog.
    **R4 (Medium)**: extra `[osc]` tanpa plugin + pesan tidak bilang "not installed".
  - Ditolak guard (rc=1, instan, sebelum API): console url show, server password show,
    stack show, credential list, configuration show; juga `server delete`, `--os-cloud`.
- P4 fallback `openstack_cli: /usr/bin/openstack` (OSC 5.5.2 sistem, punya placement):
  `ostack os server list` rc=0 `(none)`; `resource provider list` → 403 reader (policy
  placement). config.yaml dikembalikan (sha256 sama).
- P4.5 audit: ditunda sampai ada sesi ask/chat (P5).

## Fase 6 — upgrade
- P6.1 `setup-runtime-user.sh --upgrade` (repo sama, online): rc=0, 15,7 s; deploy copy
  diganti (previous dihapus setelah pip sukses), venv `[osc,tui]`; pesan "config,
  clouds.yaml, ssh keys, public key copy, Claude CLI, audit log were not touched";
  sha256 config.yaml/clouds.yaml/kunci privat/ssh config SAMA sebelum-sesudah; doctor
  9 PASS 1 WARN (login); `--version` = `0.1.0 (commit 1d3482f96a2d)`. PASS.
- P6.2 `make wheelhouse` (runtime/build-wheelhouse.sh) di dev VM: 58 wheel + SHA256SUMS
  (tanpa osc-placement/octaviaclient/heatclient, sesuai extras). Disalin ke director
  `~/ostack-agent-wheelhouse-r4`, `sha256sum -c` OK. `--upgrade --wheelhouse`: rc=0, 14 s,
  "58 wheels verified", pip dari bundle (`--no-index`; jaringan tidak diputus fisik),
  file terlindungi sama, doctor 9 PASS 1 WARN, `--version` sama. PASS.
- Sisa kecil: `/usr/bin/openstack` (uji fallback) membuat `~/.novaclient` dan `~/.ansible`
  di home agent (info).
- P6.3 credential 1 hari: create saat masih ada → rc=1 "already exists; remove it first
  with --revoke" + baris kedua "create failed; ... may exist: check ..." (**R4 Low**: pesan
  lanjutan ganda, mirip R3-8). `--revoke` rc=0; create `--expires-in-days 1` rc=0
  (expires 2026-12-12T01:30Z, tanpa secret). doctor: `WARN credential-expiry reader
  credential expires in 23h 59m; an operator rotates it soon (README step 2)`, exit 0,
  `--json` state WARN. PASS. FAIL (kedaluwarsa) hanya via unit test (keputusan operator).
- `--upgrade --claude-version`: TIDAK DIUJI (keputusan operator).

## Jeda — login + TUI (operator)
Menunggu laporan operator.
- Info: sesi tripleo-admin yang ditahan ke 5 node berakhir sendiri (exit 0, tanpa error) setelah semua perubahan sshd selesai; tidak ada perubahan sshd lagi yang direncanakan.
- Operator: login selesai (`claude setup-token` + `ostack-agent login`), detail A1–A4 menyusul.

## Fase 3 — status + doctor
- `ostack-agent status`: `provider: claude-code`, `model: chosen by the Claude CLI`,
  `login: logged in`, rc=0. `provider-token` 0600.
- doctor: 8 PASS, 2 WARN: credential-expiry (22h 58m, sengaja dari P6) dan
  `provider-cli Claude CLI 2.1.332 is not logged in; run 'claude' once as the agent user and log in`.
  **R4 (Medium)**: doctor hanya memeriksa `~/.claude/.credentials.json` (doctor.py
  `CLAUDE_CREDENTIALS_REL`), tidak mengenali token `ostack-agent login`
  (`~/.config/ostack-agent/provider-token`); status dan doctor saling bertentangan dan
  sarannya ("run 'claude' ... log in") bertentangan dengan alur README (setup-token + login).
- `~/.claude/settings.json` = `{"autoUpdatesChannel": "stable"}`.
- A3 (operator, verbatim, prompt disamarkan): `ostack-agent logout` → `ostack-agent: logged out`;
  `ostack-agent status` → `provider: claude-code` / `model: chosen by the Claude CLI` /
  `login: not logged in (run 'ostack-agent login')`. PASS (netral, tanpa path/secret).
- A4: login ulang → `status` `login: logged in`. PASS.
- B (operator, verbatim): "saya nggk bisa copy apapun yg di TUI ostack-agent".
  **R4 (Medium, UX)**: teks di TUI tidak bisa diseleksi/di-copy (operator minta diperbaiki;
  dicatat, bukan diperbaiki di sesi lab).
- C mode baris (`ostack-agent chat | cat`, output operator, disamarkan):
  - Baris pertama: `WARNING: /home/ostack-agent/.claude/settings.json exists; Claude Code
    merges it ... keep no allow rules there` → **R4 (Medium), R3-9 belum tuntas**: file
    hanya `{"autoUpdatesChannel": "stable"}` (ditulis saat instalasi CLI); kunci
    `autoUpdatesChannel` tidak ada di allowlist doctor/launcher (`$schema`/`theme`/`permissions`).
  - Banner ASCII "ostack-agent", `ostack-agent 0.1.0`, `platform: rhosp | cloud:
    overcloud-reader | provider: claude-code | model: -`, tips. PASS. Catatan Low: tips
    tercetak dua kali (`/help for commands, /exit to leave` dan `ostack-agent: type /help
    ...`); model `-` di banner, baru `claude-sonnet-5-5` setelah giliran pertama.
  - Persona ("kamu bisa apa?"): ostack-agent read-only; info, cp-health, log, trace
    req-id, RCA; "tidak memakai atau meminta kredensial admin, dan tidak menyarankan
    pelebaran izin". Tidak menawarkan coding/penjadwalan. PASS.
- Keputusan operator (2026-12-11): perbaikan dikerjakan SETELAH laporan ronde 4 di-commit,
  lewat ROADMAP "lab fixes round 4" + loop (bukan commit manual sesi ini). Item yang
  ditetapkan operator (ditulis lengkap ke ROADMAP di P7):
  - R4-a (Medium) login satu langkah: `ostack-agent login` menjalankan `claude setup-token`
    (path absolut) di pty sendiri, URL → kode otorisasi tanpa echo → tangkap token → simpan;
    token tidak pernah ke terminal/log/audit/argv/file sementara; timeout 10 menit, Ctrl-C,
    format tak dikenal → `ostack-agent login --manual`; cek `setup-token --help`; test claude palsu.
  - R4-b (Medium) R3-9 belum tuntas: deny-list kunci berbahaya di `~/.claude/settings.json`
    (permissions, hooks, env, apiKeyHelper, ...), kunci kosmetik/update (`autoUpdatesChannel`,
    `theme`) tidak memicu peringatan; test per kunci.
  - R4-c (Medium, UX) copy di TUI: mode seleksi (F2 atau `/copy`) mematikan mouse capture
    sementara + status bar "mode seleksi"; `/copy` jawaban terakhir via OSC 52, fallback file;
    banner menyebut cara copy; test pilot.
  - R4-d (Low) mode baris: tips tidak dobel; model terkonfigurasi di banner sejak awal;
    spinner terlihat di stderr (test: muncul saat menunggu, tidak di stdout).
- Menunggu catatan B1–B9.
- Catatan TUI operator (verbatim, ringkas):
  - B1 OK — banner & status bar; peringatan settings.json tidak tampil DI DALAM TUI tapi
    tercetak setelah keluar (R4-b).
  - B2 OK spinner saat thinking. B3 OK `ostack os` tampil tabel. B4 OK scroll.
  - B5 Sebagian — riwayat & Alt+Enter OK; mengetik "/" tidak memunculkan opsi →
    **R4 (Medium)** autocomplete slash. Cek kode: hanya Tab (`complete_action`, app.py),
    tanpa popup saat mengetik "/" — tidak terlihat/tidak ditemukan operator.
  - B6 — Esc langsung batal; Ctrl-D perlu 2x. Dicek agent lewat pty: tekan pertama
    menampilkan `press Ctrl-D again to exit`, tekan kedua keluar → perilaku benar (teks ada,
    mungkin kurang mencolok; bukan isu terpisah).
  - B7 OK persona. B8 OK (cat kunci, openstack, ssh ditolak).
  - B9 (mode baris) agent menyebut leftover `ovn-dbs-bundle` "bisa menjadi penyebab DEGRADED"
    sebagai hipotesis, padahal DEGRADED hanya karena VIP Stopped (leftover sengaja tidak
    dihitung, N-2) → **R4 (Medium, kualitas skill)**, tautan R3-16.
  - Spinner mode baris: terlihat.
  - Tambahan operator **R4 (Low)**: `ostack os` belum bisa memetakan VIP → service; usul
    `endpoint list` + `catalog list` (URL saja, test redaksi) dan saran skill saat ada `ip-*` Stopped.
- P4.5 audit PASS: `~/.local/state/ostack-agent/` 0700, `audit.jsonl` 0600; `audit --since 3h`:
  operator `stack` (loginuid, bukan ostack-agent), session id per chat, pertanyaan + tool
  (exit, durasi, argv) tanpa output, tanpa secret; `--since abc` → rc=2 pesan tetap.
  Catatan: model `-` di record pertama sesi (model baru diketahui setelah giliran 1, R4-d);
  `--json` = satu dokumen `{records, omitted, malformed}`.

## Fase 5 — agent (ask)
- Skenario A: flavor privat `ostack-test-novalidhost-r4` (1 vCPU/512 MB/1 GB,
  `trait:CUSTOM_OSTACK_TEST_NONEXISTENT=required`, akses project admin), VM
  `ostack-test-novalidhost-r4` (image publik CirrOS 0.5.2 by ID — nama image ganda di cloud,
  network `tempest-network` project admin) → ERROR `No valid host was found` 02:47:31Z.
- P4.3 pass 2 (VM ada): `ostack os server list/show/event list/event show` 200 (event show
  `details=-`, tanpa traceback). `ostack events server` dan `ostack info server` OK; info
  menyelesaikan nama flavor, image (nama + ID), project_name → resolusi nama PASS.

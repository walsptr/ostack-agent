# Keputusan & pertanyaan

## Keputusan yang diambil agent
<!-- YYYY-MM-DD | konteks | keputusan | alasan -->
- 2026-11-28 | urutan task M0 | Task pertama = pyproject + skeleton CLI typer + `make check`; readonly guard, redact, config, CI menyusul sebagai task terpisah | Semua task berikutnya butuh paket yang bisa di-install dan `make check` untuk DoD; ukuran tetap kecil (< 300 baris).
- 2026-11-28 | perilaku stub CLI | Stub mencetak "not implemented yet" ke stderr dan exit code 2 | Aman: tidak ada efek samping, dan tidak bisa disalahartikan sebagai hasil sukses oleh LLM/skill.
- 2026-11-28 | repo belum berupa git repository | Orchestrator menjalankan `git init` (branch `main`), menambah `.gitignore` (logs/, .venv/, cache, egg-info) dan commit awal skeleton | Protokol loop mewajibkan satu commit per task; git init lokal aman dan reversibel.
- 2026-11-28 | lingkungan dev hanya punya Python 3.14 | Kompatibilitas 3.9 hanya dicek statis (ast.parse feature_version=(3,9)); job CI Python 3.9 wajib ditambahkan di task GitHub Actions | Versi typer/openstacksdk terbaru butuh >=3.11; perlu bukti bahwa resolve di 3.9 berhasil.
- 2026-11-28 | catatan reviewer untuk task berikutnya | (a) exit code 2 bentrok dengan usage error Click — pertimbangkan kode lain saat stub diganti; (b) test stub sebaiknya assert ke `result.stderr`; (c) matikan output Rich agar ringkas; (d) saat `logs`/`node` diimplementasi, `--since`, `--node`, `--req-id`, `check` wajib divalidasi allowlist/regex + test negatif | Dicatat agar planner memasukkannya ke acceptance criteria.

## Pertanyaan terbuka untuk manusia
<!-- hal yang perlu konfirmasi; agent tetap lanjut dengan opsi teraman -->

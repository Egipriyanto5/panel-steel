# Panel Steel BARU (minimal)

Panel tugas pr.social (follow + like) dengan aksi Instagram di
**Steel cloud browser**. Ini versi baru yang sengaja sederhana,
ditulis ulang dari versi sebelum audit ketat — masalah aslinya
cuma koneksi browser kadang timeout, jadi fokus perbaikannya di
situ saja. Tidak ada CAS/fingerprint/tombstone/multi-key pin/
installer rumit dari versi audit.

## Yang diperbaiki: timeout koneksi browser

Di `steel_browser.py`:

- Timeout eksplisit per tahap: create session (30 dtk), connect
  CDP (30 dtk), goto halaman (45 dtk), tunggu tombol (15 dtk),
  klik (5 dtk).
- Retry maks **2x** dengan backoff 3 lalu 8 detik, **hanya** kalau
  timeout/error koneksi terjadi **sebelum klik** (create/connect/
  goto/tunggu tombol).
- Klik yang sudah dicoba tapi hasilnya tidak pasti (*uncertain*)
  **tidak pernah di-retry/diklik ulang**; tugasnya ditandai pending
  uncertain dan tidak diambil lagi.
- Session Steel **selalu di-release** (`finally`), tiap percobaan.
- Info error jelas tahapnya, mis. `timeout di tahap goto — gagal
  sesudah 3 percobaan, klik belum terjadi`.
- Klasifikasi sederhana: blank / login / challenge (suspend) /
  feedback / proxy gagal / rate limit.
- Profile Steel per akun dipakai ulang, proxy sticky per akun `sessttl.3600` (1 jam)
  kalau diisi, User-Agent per akun konsisten.

Timeout tidak bisa hilang 100% (jaringan/Steel/IG di luar kendali
panel) — sekarang ditangani retry + log jelas, bukan macet diam.

## Aturan main

- Cap default **10/jam + 240/24 jam**, jeda **6 menit** (Setting).
- Paralel default **50, maks 50** akun, stagger 2 detik antar akun
  saat Jalankan Semua. Steel maks **10 browser bersamaan per API
  key**, jadi paralel 50 butuh **stok minimal 5 API key**; panel
  menyebar akun ke key paling longgar (10/key).
- **Feedback**: parkir, berhenti total sampai cooldown habis,
  lalu **COBA LAGI manual** (1x recheck). Tidak ada auto-recheck.
- **Suspend/challenge**: parkir total, recheck manual saja.
  429 bukan suspend (istirahat 6 jam).
- Hanya tugas sisa (`left`) > 500, follow+like reward tertinggi.
- **Auto WD** > $0.10 ke wallet USDT BEP20 terdaftar di pr.social;
  intent disimpan sebelum POST, status unknown tidak di-submit ulang.
- State `data/state.json` tulis atomik (tmp+rename) + backup `.bak`.

## Cara pasang

```bash
unzip panel-steel-baru.zip && cd panel-steel-baru
bash install.sh
```

Installer minta buat password dashboard (min 12 karakter), lalu
jalan via Docker kalau ada, selain itu venv + systemd/manual.
Update: jalankan `bash install.sh` lagi — `.env` dan `data/`
tidak ditimpa.

Dashboard bind **0.0.0.0:18082**, buka `http://IP-VPS:18082`
(password cuma login awal). HTTP publik tidak terenkripsi,
pakai password kuat dan jangan sebar alamat panel.

## Isi API key Steel (wajib, sekali)

1. Ambil API key di dashboard **steel.dev → API Keys**.
2. Panel Steel → **Setting** → kotak
   `<<< ISI API KEY STEEL DI SINI, 1 KEY PER BARIS >>>`
   (50 akun = 5 key) → **SIMPAN SETTING**.
3. Kotak kosong lagi sesudah tersimpan itu normal; key tidak
   pernah ditampilkan ulang. Jangan kirim key lewat chat.

## Tambah akun

Tab **Akun → Tambah / Perbaiki Akun**: username IG, cookie
pr.social (export cookie-editor JSON, harus ada `token` + `kd`),
sessionid IG. Simpan, lalu **JALANKAN** per akun / **JALANKAN
SEMUA**. STOP per akun / semua (dengan konfirmasi) juga ada.
Import backup dari panel lama: Setting → Backup → IMPORT
(file export lama format `accounts` diterima; API key Steel &
password proxy lama tidak ikut dan harus diisi ulang di Setting).

## Tab dashboard

- **Akun / Feedback / Suspend** — card akun, Jalankan/Stop,
  COBA LAGI (recheck manual), Ganti IP, Reset Parkir, Hapus.
- **Log WD** — catatan withdraw otomatis.
- **Riwayat** — filter Semua/Sukses/Error/Feedback/Suspend/WD/Sistem.
- **Biaya Steel** — sesi + `creditsUsed` tercatat per akun dan
  sisa perkiraan dari saldo Wallet yang diisi manual. Saldo total
  Steel hanya ada di dashboard steel.dev (Wallet); API tidak bisa
  baca saldo total, jadi angka sisa adalah perkiraan, bukan pasti.
- **Setting** — API key, paralel/cap/jeda, Auto WD, proxy sticky,
  saldo Wallet manual, backup export/import.

## Keamanan singkat

- `data/` berisi cookie pr.social, sessionid IG, API key Steel,
  password proxy. **Jangan kirim folder `data/` atau `.env`.**
  Zip rilis tidak mengandung keduanya.
- Jangan jalankan akun yang sama bersamaan di panel lain
  (dobel follow, cap jebol).
- File export backup = akses login akun; simpan aman.

## File

| File | Isi |
|---|---|
| `engine.py` | Worker, cap/jeda, parkir, Auto WD, store |
| `steel_browser.py` | Session Steel + timeout/retry + klik |
| `dashboard.py` | Dashboard web (stdlib saja) |
| `test_panel.py` | Test mock: `python3 test_panel.py` |
| `install.sh` | Installer sederhana |

Catatan: Playwright hanya `connect_over_cdp` ke browser Steel,
tidak perlu download Chromium lokal.

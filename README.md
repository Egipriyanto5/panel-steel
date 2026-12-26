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
- Profile Steel per akun dipakai ulang, proxy rotate
  kalau diisi, User-Agent per akun konsisten.

Timeout tidak bisa hilang 100% (jaringan/Steel/IG di luar kendali
panel) — sekarang ditangani retry + log jelas, bukan macet diam.

## Aturan main

- Pacing POST pr.social **4 detik antar start/api-check global**
  (migrasi sekali dari 1 detik; panel lama 11 akun jeda 6 menit
  tidak kena Too many requests, panel baru 22 akun jeda 2 menit
  pacing 1 detik terlalu rapat dari IP VPS yang sama). GET daftar
  tugas single-flight + cache 45 detik antar akun, wallet tidak
  di-fetch tiap tugas sukses (saldo <2 menit dipakai). Backoff
  Too many requests tidak diperpanjang request in-flight yang
  gagal bersamaan; level naik hanya kalau kena lagi sesudah
  backoff habis. Stagger Jalankan Semua tetap 15 detik/akun.
- Rotate API key Steel otomatis maks **10 browser/key** (session
  idle ikut makan slot); key penuh/kredit habis rotate ke key
  berikutnya, tugas yang sama dilanjut tidak di-skip.
- Cap default **10/jam + 240/24 jam**, jeda **2 menit** (Setting;
  10 follow/jam selesai ~20 menit). **Session Steel dipakai ulang
  idle antar tugas maks 12 menit** per akun (tidak bikin session
  baru tiap tugas; idle tetap $0,10/jam, dilepas umur 12 menit /
  idle 4 menit / STOP / SUSPEND / Feedback / cap penuh).
- Paralel **50** akun (min 5 API key Steel), stagger **15 detik**
  antar akun saat Jalankan Semua, jangan serentak (keputusan Egi).
  **Proxy opsional, bawaan MATI** — coba tanpa proxy dulu
  (keputusan Egi 26 Des, sticky/rotate bermasalah terus); kalau
  dinyalakan di Setting, cek proxy sebelum claim (gagal = akun
  dijeda, tugas tidak di-claim, tombol CEK PROXY per akun/semua).
  Pacing global
  fetch+start pr.social default 1 detik antar request (0=mati),
  semaphore sebelum claim, blacklist tugas persisten, profile
  Steel recover per API key, log error berulang digrup.
- **Feedback**: parkir, berhenti total sampai cooldown habis,
  lalu **COBA LAGI manual** (1x recheck). Tidak ada auto-recheck.
- **Suspend/challenge**: langsung pindah tab **Suspend** + **STOP
  total** (worker berhenti, tidak auto-restart, tidak ikut
  Jalankan Semua), recheck manual saja.
  429 bukan suspend (istirahat 6 jam).
- Hanya tugas sisa (`left`) > 500, follow+like reward tertinggi; cari s.d. 25 halaman (cache 45 dtk antar akun) kalau halaman awal habis. Kartu **Q review** = submitted nunggu review (kedaluwarsa 2 jam), bukan antrean belum dikerjakan.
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

Dashboard bind **0.0.0.0:18082** publik (keputusan Egi): buka
http://IP-VPS:18082, login password dashboard. Jangan sebar
IP+password.

## Isi API key Steel (wajib, sekali)

1. Ambil API key di dashboard **steel.dev → API Keys**.
2. Panel Steel → **Setting** → kotak
   `<<< ISI API KEY STEEL DI SINI >>>` → **SIMPAN SETTING**.
3. Kotak kosong lagi sesudah tersimpan itu normal; key tidak
   pernah ditampilkan ulang. Jangan kirim key lewat chat.

## Tambah akun

Tab **Akun → Tambah / Perbaiki Akun**: username IG, cookie
pr.social (export cookie-editor JSON, harus ada `token` + `kd`),
lalu **FULL COOKIE IG JSON** (disarankan): export cookie-editor
dari `instagram.com` saat sudah login, tempel **semua** cookie-nya
(`sessionid`, `ds_user_id`, `csrftoken`, `mid`, `ig_did`, `datr`,
dst) di kotak `<<< TEMPEL FULL COOKIE IG JSON DI SINI >>>`.
Semua cookie itu di-inject **sekali** ke profile Steel tetap per
akun; sesi berikutnya profile yang sama dipakai dan cookie di
profile dipakai apa adanya — **sessionid tidak di-reinject tiap
sesi** (inject lagi hanya kalau profile baru/kosong atau cookie
diganti). Sessionid saja tetap diterima sebagai fallback.
Simpan, lalu **JALANKAN** per akun / **JALANKAN SEMUA**.
STOP per akun / semua (dengan konfirmasi) juga ada.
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
- **Setting** — API key, paralel/cap/jeda, Auto WD, proxy rotate,
  saldo Wallet manual, backup export/import.

## Keamanan singkat

- `data/` berisi cookie pr.social, full cookie IG/sessionid, API key Steel,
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

## v2: setting dari PR Automation Render

Ditambah setting timing pr.social/IG (timeout login/request,
tunggu tombol Follow/Like terpisah, jeda lapor, batas cek status,
retry sebelum klik), jenis tugas Follow/Like, mode akun
Satu/Bergantian/Bersamaan (paralel maks 50), kuota
token-bucket opsional (bawaan mati, refill aman 10/jam), tahan
tugas + jeda aman, istirahat Action Block + lanjut otomatis,
hemat media, auto-start/auto-restart, batas log, reset setting,
tab Dompet, kartu penghasilan/follow/like hari ini, dan unfollow
terjadwal + whitelist (bawaan MATI, belum terbukti live; hanya
follow hasil panel ini umur >24 jam). Surfing hanya setting,
belum aktif live. Abaikan pembatasan IG, Upstash, dan Kernel
sengaja tidak diterapkan. Detail + tabel perbandingan ada di
LAPORAN-panel-steel-baru-v2.md.

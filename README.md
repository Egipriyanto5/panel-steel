# Panel Steel

Panel tugas pr.social (follow + like) model Kernel: aksi Instagram
dijalankan di **Steel cloud browser**, bukan instagrapi dan bukan
browser di VPS. Tiap akun punya profile Steel sendiri
(`persistProfile` + `profileId` per akun), proxy sticky per akun
(wajib, akun tidak jalan tanpa proxy), session Steel timeout maks 5 menit (dipotong di sisi browser)
dan selalu di-release sesudah aksi; egress IP+negara dibuktikan
dari dalam session sebelum IG disentuh.

Aturan main sama seperti Panel Tugas:

- Cap **10/jam + 240/24 jam rolling** per akun, **jeda 6 menit**
  antar aksi (bisa diubah di Setting).
- Hanya claim tugas dengan sisa (`left`) **> 500**, follow+like
  digabung reward tertinggi, jeda submit pr.social ≥ 5 detik.
- **Feedback**: berhenti total sampai cooldown habis, lalu
  recheck manual 1x (tidak auto massal). Tab Feedback.
- **Suspend/checkpoint**: berhenti total 48 jam, manual-only.
  Tab Suspend. **429 bukan suspend** (istirahat 6 jam).
- **Auto WD**: balance pr.social > $0.10 langsung withdraw USDT
  BEP20 ke wallet yang terdaftar di akun pr.social itu (cek saldo
  fresh dulu, floor ke sen). Dicek 10 detik sesudah panel nyala,
  tiap 60 detik, sesudah tugas sukses, sesudah import, dan sesudah
  JALANKAN SEMUA. Anti dobel: satu WD dalam satu waktu (lock),
  intent tersimpan sebelum POST, status tidak jelas tidak pernah
  di-submit ulang. Catatan terpisah di tab Log WD (wallet tersamar).

## Cara pasang di VPS

Prasyarat: Ubuntu/Debian, `python3` (validasi installer), dan Docker
+ Compose **atau** systemd. Installer memilih Docker otomatis bila
daemon siap; paksa mode dengan `PANEL_STEEL_MODE=docker|systemd`.

1. Upload `panel-steel.zip` ke VPS, extract, masuk foldernya:
   ```bash
   unzip panel-steel.zip && cd panel-steel
   ```
2. Jalankan installer. **Dependency fail-closed:** selama
   `requirements.lock` ber-hash belum disediakan dan (untuk Docker)
   digest base image belum diverifikasi, installer berhenti kecuali
   operator eksplisit sadar risiko. Perintah yang jalan hari ini:
   ```bash
   PANEL_STEEL_ALLOW_UNHASHED_DEPS=1 PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1 bash install.sh
   ```
   (`PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1` hanya relevan mode Docker.)
   Jalur aman penuh begitu artefaknya ada:
   ```bash
   PANEL_STEEL_BASE_IMAGE=python:3.12.7-slim-bookworm@sha256:<digest-terverifikasi> bash install.sh
   ```
   dengan `requirements.lock` terverifikasi di folder sumber.
   Hash/digest tidak pernah dikarang installer. Format
   `requirements.lock` yang diterima sengaja sempit: tiap baris
   `nama==versi --hash=sha256:<64-hex>` (tanpa index/option/marker
   lain), versi lock sama persis dengan `requirements.txt`.
3. Installer minta kamu **buat password dashboard** (input
   tersembunyi, 12-128 karakter huruf/angka/`-_ .`). Tidak ada
   password bawaan. Password lama dipertahankan saat update.
4. Dashboard default **hanya bind 127.0.0.1** (localhost VPS), contoh
   `http://127.0.0.1:18082`. Dari HP/laptop akses lewat SSH tunnel /
   Tailscale / HTTPS reverse proxy. Membuka ke publik = HTTP tidak
   terenkripsi dan harus eksplisit: `DASHBOARD_BIND=0.0.0.0`
   (systemd) atau `PANEL_HOST_BIND=0.0.0.0` (Docker publish host).
   `DASHBOARD_TRUST_PROXY=1` dengan bind publik ditolak installer
   kecuali akses langsung terbukti tertutup firewall +
   `PANEL_STEEL_ALLOW_TRUST_PROXY_PUBLIC=1`.

Jalankan `bash install.sh` lagi untuk update. Update transaksional:
validasi `.env`/data/source, build Docker atau download+uji pip venv
dilakukan **sebelum** proses lama distop; stop wajib terbukti mati
(unit/container dengan cwd/label kosong = berhenti, fail-closed);
backup program/`.env`/unit/state wajib terverifikasi; file dipasang
via rename dari staging; gagal build/pip/start/healthcheck =
rollback program, `.env`, unit/container, dan venv, lalu instance
lama distart + healthcheck identitasnya dibuktikan lagi. Backup
hanya dipertahankan (dan path-nya dilaporkan) kalau rollback
sendiri gagal — isinya rahasia, jangan kirim ke siapa pun.

**`.env` dan path:** `.env` existing dinormalkan ke allowlist
(password, port 1-65535, bind/host-bind IP literal, trust-proxy,
cookie-secure, data/lock, instance ID, stagger); kunci lain
dibuang, duplikat/quote/CRLF ditolak. Adopsi `.env` dari folder
zip/home lama lebih ketat: hanya password/port/cookie-secure/
stagger yang ikut — bind publik, trust-proxy, data/lock, dan
instance ID lama **tidak** ikut. Data/lock menolak `/`, folder
sistem, home bersama/root bersama, symlink final, dan folder
existing yang bukan data/lock panel terverifikasi; chown rekursif
hanya sesudah terbukti, dan gagal chown/chmod/tulis = update batal
+ rollback. Healthcheck wajib membuktikan `PANEL_INSTANCE_ID`
instance ini (Docker/compose/systemd), termasuk URL IPv6 berkurung.

**Download/git:** download GitHub wajib pin commit diaudit
`PANEL_STEEL_COMMIT=<sha-40-hex>` (HEAD diverifikasi; branch main
hanya `PANEL_STEEL_ALLOW_UNPINNED=1`). Sumber/target git dirty
ditolak kecuali `PANEL_STEEL_ALLOW_DIRTY=1`. Target direktori
berisi file bukan panel atau symlink ditolak, tidak ditimpa.
Docker jalan uid 10001 + read-only + cap_drop ALL; systemd jalan
sebagai user penginstall (root hanya bila installer root murni +
peringatan), unit digenerate installer (file `panel-steel.service`
di repo adalah template sengaja tidak valid, jangan disalin manual)
dengan `BindPaths` data+lock dan escaping path systemd.

## ⭐ Langkah isi API key Steel (wajib, sekali saja)

API key **tidak** ditulis di kode dan **jangan dikirim lewat chat**.
Isi sendiri di dashboard:

1. Ambil API key di dashboard **steel.dev → API Keys**.
2. Di Panel Steel, buka tab **Biaya Steel > Tambah stok API key**
   (bukan Setting lagi).
3. Tempel key di kotak bertanda (1 key per baris, boleh banyak):
   ```
   <<< TEMPEL API KEY STEEL DI SINI, SATU PER BARIS >>>
   ```
4. Klik **TAMBAH KE STOK KEY** (diminta password dashboard lagi /
   reauth). Key hanya tampil tersamar, tidak pernah ditampilkan utuh.
5. **Wajib juga: sync saldo Wallet** di tab Biaya Steel yang sama.
   Tanpa sync Wallet, session Steel ditahan (fail-closed) — panel
   tidak menebak sisa kredit. Sisa yang ditampilkan adalah estimasi
   (saldo sync terakhir dikurang usage tercatat sesudahnya), bukan
   saldo resmi real-time; sync ulang sesudah top-up.

Key tersimpan lokal di `data/state.json` di VPS ini saja
(permission 600), tidak masuk log dan tidak masuk zip.

## Setting proxy (wajib)

Di tab Setting: centang **Proxy NYALA**, isi host, port,
username, dan kotak:

```
<<< ISI PASSWORD PROXY DI SINI >>>
```

DataImpulse: host **`gw.dataimpulse.com`**, port **`823`** — port
10000 dari setting/backup lama otomatis dibetulkan ke 823 (sticky
panel ini lewat `sessid` di port 823, bukan mode sticky-per-port
10000-20000). Username isi login dasar saja (boleh
`login__cr.id`); tiap akun otomatis dapat username sticky sendiri
(`__sessid.<hash>;sessttl.60`, atau `;sessid.…` kalau sudah ada
targeting `__cr.…`) dan dikirim ke Steel sebagai `proxyUrl`, jadi
IP keluar per akun stabil ±60 menit dan beda antar akun.

Proxy **dites sebelum tiap session Steel dibuat** (dan sebelum
claim tugas). Tes gagal → panel ganti IP (sessid baru) dan tes
lagi maks 3x; `Proxy failed` di dalam session Steel → ganti IP
lalu ulangi aksi yang sama. Proxy mati/belum lengkap/gagal terus =
akun **tidak jalan** dan session tidak dibuat (tidak diam-diam
jalan tanpa proxy).

## Tambah akun

Tab **Akun → Tambah / Perbaiki Akun**, isi 3 kotak:

1. **Username IG**
2. **Cookie pr.social** — export cookie-editor JSON dari pr.social
   (harus ada `token` dan `kd`)
3. Kotak `<<< TEMPEL SESSIONID IG DI SINI >>>` — sessionid dari
   Ig Hub / DB acc. Ini di-inject sebagai cookie ke Steel profile
   akun itu tiap session dibuat.

Lalu klik **SIMPAN AKUN**, kemudian **JALANKAN** per akun atau
**JALANKAN SEMUA**. **STOP** per akun / semua juga ada.
Session pertama membuat profile Steel baru; `profileId`-nya
disimpan otomatis per akun dan dipakai lagi berikutnya.

Perbaiki akun sesi mati / kena Feedback / Suspend: isi username
yang sama + sessionid baru, parkirnya bersih otomatis.

## Tab dashboard

- **Akun** — akun sehat + form tambah akun + JALANKAN/STOP semua.
- **Feedback** — akun kena feedback, berhenti total sampai
  cooldown habis, lalu JALANKAN untuk recheck 1x.
- **Suspend** — akun suspend/checkpoint berhenti total 48 jam,
  manual-only (RESET PARKIR / JALANKAN manual, tidak auto-recheck).
- **Log WD** — catatan withdraw otomatis.
- **Setting** — proxy, Auto WD, cap, jeda, dan (stok API key ada di tab Biaya Steel)
  **Custom User-Agent Steel**. Default-nya UA Android Chrome
  `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36
  (KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36`
  (bukan UA bawaan Steel); kosongkan lalu SIMPAN SETTING untuk
  balik ke default. UA dipakai di setiap session Steel baru.

## Keamanan

- Dashboard default bind **127.0.0.1** saja. HTTP-nya sendiri tidak
  terenkripsi: kalau bind/publish dibuka ke publik
  (`DASHBOARD_BIND=0.0.0.0` / `PANEL_HOST_BIND=0.0.0.0`), password
  dan cookie bisa disadap di jaringan. Akses aman lewat HTTPS
  reverse proxy / SSH tunnel / Tailscale.
- Aksi sensitif (tambah/perbaiki/hapus akun, key, setting, proxy,
  export/import, start, toggle, ganti IP, reset parkir, sync Wallet)
  meminta **reauth password dashboard** lagi, bukan cuma sesi login.
  File export = akses login semua akun (tanpa API key Steel &
  password proxy), jangan kirim ke siapa pun.
- `data/` berisi cookie pr.social, sessionid IG, API key Steel,
  dan password proxy. **Jangan kirim folder `data/` atau `.env`
  ke siapa pun.** Zip rilis tidak mengandung keduanya.
- Jangan jalankan akun yang sama bersamaan di Panel Steel dan
  Panel Tugas / DB acc (dobel follow, cap jebol).

## File

| File | Isi |
|---|---|
| `engine.py` | Claim pr.social, cap/jeda, klasifikasi, Auto WD, store |
| `steel_browser.py` | Session Steel + Playwright CDP + klik Follow/Like |
| `dashboard.py` | Dashboard web (stdlib saja) |
| `test_logic.py` | Unit test: `python3 test_logic.py` |
| `install.sh` | Installer 1 perintah |
| `docker-compose.yml` / `Dockerfile` | Jalan via Docker |

Catatan: Playwright hanya `connect_over_cdp` ke browser Steel,
jadi tidak perlu `playwright install` / download Chromium lokal.

## UI Panel Tugas (v2)
Dashboard gaya Panel Tugas: statistik saldo/akun/aktif/Feedback/Suspend,
tab Akun/Feedback/Suspend/Log WD/Riwayat/Setting, card akun + IP proxy,
JALANKAN SEMUA / JALANKAN ULANG / STOP SEMUA, COBA LAGI, GANTI IP,
import/export backup (reauth password; API key Steel & password proxy
tidak ikut export dan dipertahankan saat import), setting paralel akun,
SIMPAN + TES PROXY, export log WD. Mesin follow/like tetap Steel profile.
Update via install.sh mempertahankan data/ + .env + API key + akun lama.

## UI Panel Tugas + import akun aktif
UI dashboard sama seperti Panel Tugas (header, total saldo, banner
Feedback/Suspend, statistik Aktif/Jeda/STOP/Macet/Siap WD, tab,
card akun 2 kolom, bottom bar JALANKAN SEMUA/ULANG/CEK/STOP).
Di Panel Tugas lama: Setting > Backup > EXPORT AKUN AKTIF KE PANEL
STEEL (reauth password; hanya akun aktif, tanpa Feedback/Suspend/
STOP/macet/sesi mati). Di Panel Steel: Setting > pilih file (nama
file + jumlah akun langsung tampil), lalu IMPORT FILE ITU — ada
progress kirim dan error jelas kalau gagal. API key Steel, password
proxy, dan profile Steel lama dipertahankan.

## Layout mock Yus + Biaya Steel + rotasi API key (v3)

Dashboard layout profesional mock Yus Jas: sidebar Ringkasan / Akun /
Feedback / Suspend / **Biaya Steel** / Log WD / Riwayat (filter
kategori) / Setting, hero saldo + rem keamanan P0, KPI, banner risiko,
card akun, command bar bawah.

**Stok + rotasi API key Steel:** tab **Biaya Steel > Tambah stok API
key** — tempel 1 key per baris, boleh 3, 4, 10, atau lebih sekaligus
(Egi isi sendiri, hidden; key hanya tampil tersamar `••••1234`).
Urutan pakai = urutan stok. Kalau buat session Steel gagal karena
kredit habis / `insufficient_funds` / `budget_exceeded` / key invalid,
key itu ditandai **habis**; kalau rate-limit / 429 / concurrency,
key **cooldown 15 menit**; panel otomatis lanjut ke key berikutnya
tanpa menghentikan akun. Tombol **Reset sehat** / **Hapus** per key
ada di tabel stok. Key lama 1 biji dari Setting versi sebelumnya
otomatis dimigrasi jadi Key utama. Stok key tidak ikut export dan
dipertahankan saat import.

**Biaya Steel:** `creditsUsed` tiap session dicatat per key/akun
(kalau Steel tidak memberi angka, biaya diestimasi dari durasi
session). Tab Biaya menampilkan usage hari ini/30 hari, session,
biaya per tugas sukses, usage per key, dan estimasi sisa kredit =
saldo Wallet terakhir (sync manual dari Wallet Steel) dikurang usage
sesudah sync, lengkap burn rate + alert sisa menipis.

**P0 Yus:** circuit breaker aktif (≥3 suspend/feedback/429/jam =
fleet ditahan 6 jam, hanya 1 canary manual observasi 24 jam),
stagger start 20 detik/akun, paralel hard cap 3, reservasi attempt
atomik sebelum claim (fleet maks 9/jam, per akun maks 3/jam),
pending task persisten, Feedback/Suspend manual, blank_render /
proxy-failed maks 1 retry sebelum klik dan 0 retry sesudah klik
tidak pasti, profile Steel terikat per API key/project, import
tidak menghidupkan akun terparkir dan setting divalidasi/clamp,
reset parkir wajib reauth password, XSS nama/label di-escape,
state korup dikarantina + save fsync, lock anti-dobel atomik
fail-closed di folder lock akun (default `<data>/account-locks`;
panel lama hanya ikut kalau `PANEL_LOCK_DIR` sama + user sama), login rate-limit + audit, header keamanan.
HTTPS lewat reverse proxy/Tailscale/SSH tunnel — HTTP publik
tidak terenkripsi.

**Bukti video Steel:** session ID tiap tugas/health/recheck disimpan
(sukses maupun error: Feedback/Suspend/429/sesi mati/macet). Card
akun menampilkan link **🎬 Session terakhir** dan **🎬 Bukti error
terakhir** (error tidak ketimpa sukses berikutnya); tab **Riwayat**
menampilkan tabel Session Steel terakhir + link bukti di tiap event.
Link mengarah ke `https://app.steel.dev/sessions/<session-id>` —
replay video session itu di dashboard Steel (login Steel Egi).
Gagal buat session (kredit habis dsb, belum ada session) tidak
menimpa bukti terakhir.

**Blocker Yus 1-8 + UA:** circuit/canary dicek terus di worker
(bukan cuma start; canary atomik, tidak diperpanjang), health/recheck
ikut semaphore global maks 3 + stagger 20 detik + attempt budget +
lock akun, reservasi attempt lintas proses (file lock + reload state)
dengan cap fleet jam/24 jam dan per akun jam/24 jam, pending task
di-resume (claimed lanjut tanpa claim ulang; api_check/uncertain hanya
api-check, tidak klik ulang; TTL 2 jam; SLOTS_TAKEN masuk blocked
registry 1 jam), Feedback pulih lewat health bersih, generation token
stop-and-wait untuk stop/repair/delete/import/reset (ganti IP ditolak
saat jalan), verifikasi login/target/state sesudah klik di Steel
(gagal verifikasi sesudah klik = uncertain, 0 reclick), klasifikasi
challenge/login/feedback sebelum blank_render. UA divalidasi printable
ASCII `Mozilla/...` 20-512 (rusak = default), dipin per akun/profile,
snapshot per tugas, UA efektif dicatat di usage Steel.

## Audit Yus 04:39 (fix urutan)
Canary hanya akun sehat + maks 1 attempt, kedaluwarsa/gagal tidak exempt,
incident circuit dihitung akun unik. Stop-and-wait nyata (mutasi batal kalau
worker belum mati), cek gate sebelum claim/session/klik/api-check/WD.
Pending `action_started`/`click_attempted` tidak klik ulang (api-check saja),
exception klik = uncertain. Verifikasi login/target/state scope terlihat +
segmen URL eksak, klasifikasi teks dialog/heading saja. Profile legacy tanpa
ikatan key tidak dipakai/diasumsikan; UA dipin per profile/key + readback
`navigator.userAgent` dicatat (ua_effective/ua_match). Import/save tidak reset
attempt budget/WD intent/history; Feedback health bersih = probe 1 aksi
(count dipertahankan). Semaphore Steel cek stop + deadline, release retry.
Wallet sync invalid ditolak; sisa <=0 / budget harian lewat = session ditahan.
Key invalid (401/403) bukan habis permanen (reset manual). State backup .bak +
restore korup + banner, schema/clamp semua jalur, CSP + onclick JSON-escaped,
reauth repair/hapus akun/hapus key, toggle enabled + STOP persisten,
api-check gagal tidak dicatat OK (pending dipertahankan).

## Audit Yus 07:14 (fix semua)
Canary end-to-end 1 session (reservasi tidak deadlock gate sendiri, attempts
dikonsumsi saat session mulai, kedaluwarsa boleh diganti canary sehat baru,
observasi 24 jam maks 1 session). Identitas canonical lowercase + dedupe
session sama + tombstone hapus-readd (parkir/budget/enabled/WD tidak reset).
State/gate lintas proses: save flock + merge ketat proses lain, semaphore
slot file maks 3, stagger file, WD file lock. Stop semua persisten termasuk
WD loop. Pending uncertain tidak hilang saat api-check/gate/stop gagal,
pending rusak dikarantina, queue TTL. Attempt token tidak dilepas sesudah
aksi eksternal; fetch/claim/api-check/WD/proxy standalone debit budget.
Klik follow scope header, like scope article, shortcode case-sensitive.
Proxy exception sesudah klik = uncertain (bukan retry IP). Snapshot proxy
utuh + salt yang dites = yang dipakai session, rotasi maks 3/24 jam tercatat.
UA pin profile menang atas snapshot, readback sebelum buka IG, mismatch
(platform/mobile/touch/viewport) stop sebelum IG. Klasifikasi scope
dialog/banner/heading saja; health ok wajib login terverifikasi. Feedback
probe tepat 1 aksi klik pelaku ("sudah follow/like" tidak reset count),
recheck 429/PleaseWait jadi incident+eskalasi. Import atomik + schema ketat,
settings sensitif tidak dari file, wd_log amount XSS dibuang, account_id
stale direset. State korup tanpa backup valid = fail-closed (tidak menimpa).
Key 403 polos = cooldown (bukan invalid permanen), reservasi budget Steel
per session, creditsUsed hanya field eksplisit finite. Dashboard bind
default 127.0.0.1, reauth aksi sensitif + lockout, body validation,
Wallet NaN/Infinity ditolak. Lock akun stale takeover atomik (rename).
Requirements dipin; installer git pull gagal = update batal.

## Audit Yus 07:25 (fix semua)
Canary satu tugas sampai api-check: gagal proxy/fetch/claim/create sebelum
session Steel dibuat melepas reservasi canary (tidak deadlock 24 jam, session
tidak habis); pending api_check/uncertain canary tetap boleh menyelesaikan
api-check sesudah 1 session. State flock fail-closed (flock/merge gagal =
tidak menulis), merge canary/fleet pakai timestamp event, tmp mkstemp,
backup atomik hanya state valid, state hilang baca backup, backup {} ditolak.
WD reload intent di dalam lock, state korup WD ditahan, mutasi
(import/hapus/reset) memegang WD lock selama mutasi. Dedupe identitas
sessionid + ds_user_id + cookie pr.social (load/import/tambah), tombstone
termasuk profile/UA/proxy salt. Semua aksi eksternal debit fleet budget
(token tugas tidak menutup banyak request; api-check debit per POST, clamp
attempts). Paralel mengikuti setting (1 = 1 slot), stagger antar-session
global, slot/lock heartbeat + takeover hanya pid mati. Buka STOP persisten
butuh reauth (start/start_all/start_ulang/tambah akun). Pending uncertain
lama eskalasi manual, claim ambigu tercatat sebelum POST, merge pending
memilih state terberat, queue legacy TTL mulai sekarang. Scope klik
header/article terikat target, login wajib indikator home, klasifikasi
dialog/alert/status, URL segmen eksak, 429 bukan proxy, blank konten utama.
Snapshot proxy tidak ditimpa settings live. UA wajib Android+Mobile+Chrome,
readback kosong/mismatch/viewport gagal = stop sebelum IG, profile/pin tidak
disimpan saat mismatch, usage mencatat UA pin efektif. Feedback probe tepat
1 session (bukan klik pelaku = parkir lagi), PleaseWait incident+canary_failed.
Import atomik rollback memory saat save gagal, proxy settings + wd_log tidak
dari file (wd_log merge), baris invalid dihitung+dilog, akun restore stopped.
Budget fail-closed: Wallet belum sync = session ditahan, sisa dikurangi
reservasi, credits create dipakai, release_unknown tercatat+alert. Reauth
start/tambah, password non-ASCII aman, sesi idle 30 menit + maks 5, CSP nonce.
Lock folder privat 0700, export di bawah state lock, installer bind localhost
+ .env 600, systemd hardening, Docker base dipin.
Catatan: lock akun Panel Lama hanya ikut kalau folder lock sama
(PANEL_LOCK_DIR sama); jangan dobel jalan manual. CSP script-src-attr masih
unsafe-inline karena onclick inline dashboard.

## Audit Yus 07:35 (bagian installer)
Installer: pin commit opsional `PANEL_STEEL_COMMIT` (tanpa itu main
terbaru + peringatan), hash-lock `requirements.lock` dipakai otomatis
bila ada (saat ini belum ada, transitif belum ter-hash), pip tidak
di-upgrade tak terpin, service systemd jalan sebagai user penginstall
(root hanya kalau installer root murni + peringatan), healthcheck
nyata sesudah start (gagal menjawab = installer error, bukan klaim
berhasil). Docker non-root + healthcheck; compose publish host
default 127.0.0.1 lewat `PANEL_HOST_BIND` terpisah dari bind
container, read-only, cap_drop ALL, no-new-privileges. README
diluruskan: bind localhost default, API key di Biaya Steel, sync
Wallet wajib (tanpa itu session ditahan), reauth aksi sensitif.

## Audit Yus 07:49 (fix dashboard/installer)
Auth: lockout login + reauth (10 gagal/15 menit per IP) tidak lagi
diperpanjang oleh percobaan selama terkunci — berakhir maks 15 menit
sesudah gagal ke-10. Cookie `Secure` + HSTS + `Cache-Control: no-store`
bila HTTPS terdeteksi dari reverse proxy (`X-Forwarded-Proto=https`
dipercaya otomatis hanya saat bind loopback; proxy mesin lain set
`DASHBOARD_TRUST_PROXY=1` di `.env` dan tutup akses langsung ke port
dashboard, header itu bisa dipalsukan). Logout menghapus cookie.
Sesi maks 5: yang kedaluwarsa/idle dibuang dulu, sesi aktif tidak
diusir — login baru ditolak kalau 5 sesi aktif. Slow-drip: total baca
header maks 30 detik, body maks 60 detik (import 180 detik), bukan
per-byte. Form Setting/Biaya memakai etag: form basi (setting berubah
di tab/proses lain) ditolak 409 dan data dimuat ulang, bukan menimpa.
Export ditolak kalau state korup tanpa backup valid atau state di
disk berubah oleh proses lain (stale); hasil export divalidasi sebelum
dikirim. `/api/status` diambil di bawah lock (snapshot konsisten,
tidak torn). `/healthz` mengaku `{"app":"panel-steel"}` dan dipakai
healthcheck installer/Docker/compose — aplikasi lain di port yang sama
tidak lagi diklaim berhasil.
Installer: zip extract bersarang/rata di home dimigrasi ke
`~/panel-steel` (folder asal tidak di-chmod/dihapus, data/.env lama
ikut hanya kalau target belum punya); download ke staging, divalidasi
compile, disalin atomik per file; proses lama (systemd/docker/manual
dari folder panel) distop sebelum file diganti; pin commit diverifikasi
HEAD-nya; data dir (`PANEL_DATA_DIR`) dibuat 700, symlink data/.env
ditolak, state di-backup `state.json.pre-install-*` sebelum update;
installer via sudo menaruh panel di home user panel dan file tidak
tertinggal milik root (data Docker tetap uid 10001); unit systemd
di-generate langsung dengan path ter-quote (tanpa sed), `Restart=
on-failure` (nilai lama `unless-stopped` tidak valid di systemd) +
hardening. Dependency: pip tidak di-upgrade, `--only-binary`, hash-lock
dipakai bila `requirements.lock` ada — file itu saat ini belum ada,
jadi dependency transitif jujur belum ter-hash.

## Audit Yus 08:08 (fix dashboard/browser/installer)
UI: card akun menampilkan pending tugas (state + target) dan WD
belum jelas, dengan tombol **Resolve pending** / **Resolve WD**
(confirm cek pr.social dulu + reauth password; resolve tidak klik
ulang / tidak submit WD ulang). Alert Ringkasan menghitung
pending/WD/orphan; daftar orphan Steel (release belum
terkonfirmasi, link bukti, status jelas bukan bukti masih hidup)
di tab Biaya Steel. Egress Steel dibuktikan dari dalam session
(IP+negara cocok tes proxy salt yang sama) sebelum cookie
di-inject/IG disentuh; snapshot proxy/settings dibekukan di awal
tugas. Orphan: timeout session Steel dipotong maks 5 menit di
sisi browser, id dari websocketUrl dipakai buat release, biaya
orphan/release-unknown ditagih maksimum session penuh, timeout
create/release adalah budget total (connect+read). Klasifikasi:
evaluate gagal = macet (bukan ok), overlay fixed/absolute besar
tanpa role terdeteksi, device viewport/DPR dipin deterministik
per akun (akun lama bisa berubah sekali lalu stabil; model
client-hints tetap dari Steel dan dicatat), viewport dibuktikan
CDP layout metrics + ukuran screenshot render, bukan cuma
innerWidth yang baru diset. Lock: default `<data>/account-locks`
(bukan /tmp yang terisolasi PrivateTmp/tmpfs); installer systemd
menambah BindPaths kalau lock di /tmp, Docker volume lock —
panel lama hanya ikut kalau `PANEL_LOCK_DIR` sama + user sama.
Import dashboard schema ketat (field dikenal, tipe/ukuran,
NaN/Infinity ditolak, setting sensitif dibuang sebelum engine).
Installer: stop hanya instance yang menunjuk folder ini (unit/
container instance lain = berhenti + jelaskan), healthcheck
identitas instance (`PANEL_INSTANCE_ID`) + proses/container yang
baru distart, salin program all-or-nothing dengan rollback,
adopsi .env/data lama divalidasi (symlink ditolak), pin commit
wajib buat download + HEAD terverifikasi, chown data/lock sesuai
mode (systemd user panel, Docker uid 10001), Docker publish host
default 127.0.0.1. Export: stat state sebelum/sesudah harus sama
(race proses lain = 409, hasil dibuang), log WD snapshot konsisten
+ header jumlah WD unknown. Lockout: IP klien asli dari
X-Forwarded-For hanya dari proxy tepercaya (bind loopback /
`DASHBOARD_TRUST_PROXY=1`), cap global 100 gagal/15 menit.
Dependency jujur: versi langsung dipin, transitif belum ter-hash
(`requirements.lock` belum ada), base image belum digest.

## Patch installer sesudah 08:08 (menggantikan catatan dependency lama)
Installer sekarang fail-closed: tanpa `requirements.lock` ber-hash
wajib `PANEL_STEEL_ALLOW_UNHASHED_DEPS=1`, dan Docker tanpa digest
base image terverifikasi wajib `PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1`
atau `PANEL_STEEL_BASE_IMAGE=...@sha256:<digest>`. Adopsi `.env`
allowlist (bind publik/trust-proxy/data/lock tidak ikut), guard
path data/lock/target, stop terverifikasi (cwd/label kosong =
berhenti), backup wajib + rollback program/unit/container/venv
bila build/pip/health gagal, instance ID wajib di healthcheck,
chown/writability fatal, dan template systemd sengaja tidak valid
untuk salinan manual. Catatan audit 07:35-08:08 di atas adalah
riwayat; bagian "Cara pasang" adalah perilaku berlaku.

## Audit Yus 08:27 + merge patch Yus (engine/dashboard/steel/installer)
Engine/dashboard: start/quiesce atomik lintas proses (fleet hanya
dibuka start yang benar-benar spawn), WD akun terhapus/credential
berubah tidak POST, `claim_confirmed` hanya dipercaya dengan
fingerprint credential cocok (import selalu strip), safe-resolve
eksplisit + guard tepat sebelum request/session, canary owner
token + rotasi key kedua, CAS/lease heartbeat, save rollback,
debit per request engine, tombstone masa depan/backup corrupt
fail-closed, Feedback probe sanitize, schema/timestamp ketat,
lock takeover hanya pid mati, pending/orphan tombstone lintas
proses. Dashboard: XFF hanya peer proxy tepercaya + hop terakhir,
lockout atomik 429, export hash-snapshot 409 bila disk stale,
resolve wajib confirm+expected, rollback setting/Wallet, import
schema/`rem` ketat. Patch Yus steel_browser/installer/Docker/
systemd digabung apa adanya dari zip patch 08:08. Test gabungan
121 OK lokal; belum live proof, canary tetap sesudah audit ulang.

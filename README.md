# PKM Manager — Simbelmawa Logbook & Arsip Tim

**In English:** a team web app for Indonesian student grant teams (PKM) to log their
activities and spending, then sync them to Simbelmawa, the government reporting portal.
Members drop photos of receipts; the team lead pulls them into the logbook, where
**Gemini (default model `gemini-2.0-flash`) reads each receipt into structured line items**
(item, unit, price, qty, total, date). Every AI result is flagged *needs review* and is
never written to the server until a person accepts it. FastAPI + Jinja/HTMX + SQLite,
no front-end build. Deployed on a Google Compute Engine VM behind Caddy (HTTPS), with
GitHub Actions CD on every push to `master`. Built for and used by a 5-person team.
The UI is in Indonesian.

<sub>Screenshots below use made-up demo data (`DEMO` project), not a real team.</sub>

| Team dashboard | Expense logbook with receipt queue |
| --- | --- |
| ![Team dashboard](docs/screenshots/dashboard.png) | ![Expense logbook](docs/screenshots/keuangan.png) |

![Activity timeline](docs/screenshots/kegiatan.png)

---

Aplikasi tim untuk **mengisi**, **mengarsip**, dan **menyinkronkan** Logbook
Kegiatan & Keuangan ke [Simbelmawa](https://simbelmawa.kemdiktisaintek.go.id).
Satu workspace dibagi beberapa anggota: anggota cukup **drop berkas**, satu
**maintainer** menariknya ke tabel logbook (dibantu **AI**) lalu sinkron ke
Simbelmawa. UI penuh (sidebar, dashboard, tabel inline-edit, tema gelap/terang)
tanpa npm/build — Jinja + HTMX saja.

> Hanya untuk akun & data milik sendiri. Tool ini membungkus API resmi yang sama
> yang dipakai web Simbelmawa — token & data tidak dikirim ke mana pun selain ke
> server Simbelmawa (dan, bila diaktifkan, ke Gemini untuk membaca nota).

## Fitur

- **Dashboard tim** — ringkasan kegiatan/keuangan, antrian pending, draft AI, bar sinkronisasi, aktivitas terakhir.
- **Drop Arsip** — anggota men-drop foto/nota + catatan singkat ke antrian maintainer (bukan langsung ke Simbelmawa).
- **Logbook Kegiatan & Keuangan** — tabel inline-edit, baris kosong otomatis, total terhitung, chip status (pending/sinkron/error/AI).
- **AI (opsional, Gemini)** — "Baca nota" mengekstrak item/harga/qty dari struk; autofill draft kegiatan. Hasil AI **selalu** ditandai *perlu review* dan tak pernah ditulis langsung ke server.
- **Anggota** — kelola tim, pilih "kamu masuk sebagai siapa", pilih proyek aktif.
- **Sinkron Simbelmawa** — push antrian pending, tarik (pull) entri server, hapus entri server.
- **Mode dosen** — akun dosen pendamping masuk ke papan validasi sendiri: semua entri dalam satu daftar (tanpa paginasi), filter status, setujui/tolak per baris tanpa kehilangan posisi, dan aksi massal yang benar-benar berfungsi.

## Arsitektur

```
  Browser (UI HTMX)  ──►  FastAPI (backend-proxy, pegang token)  ──►  API Simbelmawa
   sidebar/dashboard      Store SQLite (antrian + arsip +              (Laravel, JWT)
   tabel inline-edit       members + cache remote)              ──►  Gemini API (opsional)
                          Synchronizer (push/pull) · app/ai.py        (baca nota / draft)
```

Kenapa pakai backend-proxy: API Simbelmawa tidak bisa dipanggil langsung dari
browser origin lain (CORS) dan token JWT tidak boleh bocor ke front-end publik.
Backend kecil ini yang memegang token dan meneruskan request.

## Setup (sekali)

```bash
pip install -r requirements.txt
cp .env.example .env      # lalu isi username & password
```

## Jalankan UI web

Jalankan lewat **interpreter venv**, jangan `uvicorn` global:

```bash
# Windows (PowerShell)
.venv\Scripts\python.exe -m uvicorn app.main:app --reload

# Linux / macOS
./.venv/bin/python -m uvicorn app.main:app --reload

# buka http://127.0.0.1:8000
```

> Kalau `uvicorn` global yang terpanggil, kamu akan kena
> `TypeError: Router.__init__() got an unexpected keyword argument 'on_startup'`.
> Itu bukan bug aplikasi: FastAPI 0.115 butuh `starlette<0.42`, sementara Python
> global biasanya sudah punya starlette 1.x. `requirements.txt` sudah mem-pin
> rentang yang benar — pastikan saja venv-nya yang dipakai. Produksi aman karena
> systemd memanggil `$APP_DIR/.venv/bin/uvicorn` secara eksplisit.

Login web sekarang **multi-akun**: tiap anggota masuk dengan **akun Simbelmawa-nya
sendiri** di halaman `/login`. Nama & peran (Ketua/Anggota) **diambil otomatis dari
Simbelmawa** — tak perlu diisi manual. Centang **"Ingat saya"** supaya sesi pulih
sendiri setelah server restart (password disimpan terenkripsi pakai `SECRET_KEY`).
Login Simbelmawa inilah gerbang aplikasinya; proyek asli + roster tim muncul setelah
masuk, dan proyek aktif dipilih di halaman **Anggota → Proyek aktif**.

Alur tim:

1. **Anggota** buka **Drop Arsip** → pilih jenis (kegiatan/keuangan) → lampirkan
   berkas + catatan singkat → "Kirim ke maintainer". Masuk antrian **Arsip masuk**.
2. **Maintainer** buka **Kegiatan**/**Keuangan** → "Tarik ke tabel" dari rail arsip,
   atau ketik langsung di baris kosong paling bawah (baris baru muncul otomatis).
3. Klik **AI** (kegiatan) / **Baca nota** (keuangan) untuk isi otomatis → baris
   ditandai **AI · review** → anggota **terima** (✓) → jadi `pending`.
4. **Sinkron** (per tabel atau "Sinkron semua" di topbar) → `pending → synced`
   (sukses) atau `error`. "Tarik dari server" menampilkan entri yang sudah ada.

### AI (opsional)

Isi `GEMINI_API_KEY` di `.env` (gratis di <https://aistudio.google.com/apikey>) untuk
ekstraksi nota & draft kegiatan dengan Gemini. **Tanpa kunci**, fitur tetap berfungsi
dengan tebakan heuristik lokal (akurasi rendah, ditandai keyakinan kecil) sehingga UI
bisa didemokan offline. AI tidak butuh dependency tambahan (pakai `httpx`).

## Mode dosen (validasi logbook)

Login dengan **akun dosen pendamping** (NIDN) otomatis membuka papan validasi di
`/dosen`; akun mahasiswa tetap masuk ke dashboard tim seperti biasa. Jenis akun
dibaca dari Simbelmawa sendiri (`GET /user` → `active_perans[].kd_kelompok_peran`,
`"DP"` = dosen), bukan dari pengaturan lokal — jadi tak ada yang perlu dicentang.

Kedua peran tidak saling tembus: Simbelmawa membalas 401 kalau dosen menyentuh
endpoint `/mahasiswa`, jadi aplikasi ikut mengunci layar pengisian untuk dosen dan
layar validasi untuk mahasiswa.

### Kenapa tidak pakai UI resmi saja

Papan ini ada karena tabel validasi di SPA resmi punya dua cacat yang bikin kerja
dosen lambat (keduanya terbaca langsung di bundel `/v2` mereka):

| Masalah di UI resmi | Di sini |
| --- | --- |
| Tombol **"Setujui Semua"** dirender tanpa handler `onClick` sama sekali — diklik, tak terjadi apa-apa. **"Tolak Semua"** hanya menutup panel. | Aksi massal benar-benar memanggil API satu per satu lalu melaporkan berapa yang berhasil/gagal. |
| Tabel dipaginasi 10 baris dan **selalu balik ke halaman 1** tiap kali satu entri divalidasi (`X(0, z)` setelah sukses). Dosen yang bekerja di halaman 4 harus menavigasi ulang tiap klik. | Semua halaman digabung jadi **satu daftar**. Validasi satu baris hanya menukar baris itu — posisi gulir, filter, dan pilihan tetap utuh. |

Server memaksa `per_page=10` (parameter `per_page` diabaikan), jadi penggabungan
halaman dilakukan di sisi backend: `SimbelmawaClient.iter_dosen_entries()` menarik
semua halaman sekali, `app/dosen.py` menyimpannya sebentar di cache proses lalu
memperbarui status di tempat setelah tiap keputusan — tak ada refetch, tak ada
lompat halaman.

### Yang ada di papan

- **Papan skor** Belum diproses / Disetujui / Ditolak / Semua — sekaligus jadi filter.
- **Pilih banyak** lewat centang, dengan **Setujui/Tolak terpilih** dan **Setujui semua**
  (jumlahnya ditulis di dialog konfirmasi). Baris yang tersembunyi filter otomatis
  dilepas centangnya, jadi aksi massal tak pernah menyentuh entri yang tak terlihat.
- **Tab Kegiatan & Keuangan**, pratinjau nota/berkas, durasi + bar capaian, total rupiah.
- **Pemilih tim** bila dosen mendampingi lebih dari satu usulan.

> Keputusan validasi bisa dibatalkan, tapi **tidak dari sisi dosen**: entri yang sudah
> diproses kehilangan tombol aksinya sampai **mahasiswa mengedit entri itu** dari akunnya,
> barulah statusnya balik ke "Belum Diproses". Karena butuh orang lain untuk membatalkan,
> tiap aksi (terutama massal) tetap minta konfirmasi yang menyebut jumlahnya.

## Jalankan via CLI / cron

```bash
python cli.py login                                  # tes login
python cli.py projects                               # ambil id_usulan
python cli.py import-keuangan <id_usulan> data.csv   # bulk import dari CSV
python cli.py sync keuangan <id_usulan>              # push antrian pending
python cli.py pull kegiatan <id_usulan>              # lihat isi di server
```

## Deploy online (akses tim 5 orang)

Lihat **[DEPLOY.md](DEPLOY.md)** — panduan ke Google Cloud Compute Engine
**Always Free `e2-micro`** ($0, tanpa Docker): Python venv + uvicorn (systemd) + Caddy
native (HTTPS otomatis). Tinggal jalankan **`bash deploy/setup.sh`** di VM.

Gerbangnya adalah **login Simbelmawa per-akun** — tanpa akun yang valid, semua
halaman dialihkan ke `/login`, jadi tak ada URL yang kebuka untuk publik. Set
`SECRET_KEY` tetap di `.env` saat online (dipakai tanda tangan cookie **dan**
enkripsi password "Ingat saya") supaya sesi tetap valid antar-deploy. DB + uploads
ditaruh di `DATA_DIR` (volume persisten saat deploy).

## API yang dibungkus (hasil reverse-engineer SPA resmi)

| Operasi | Endpoint |
|---|---|
| Login | `POST /api/auth/login` (multipart: `username`,`password`) → `access_token` (5 jam) |
| List logbook | `GET /api/mahasiswa/logbook-{kegiatan\|keuangan}` |
| List entri | `GET /api/mahasiswa/logbook-{jenis}/{id_usulan}/isi-logbook?page=N` |
| Buat entri | `POST /api/mahasiswa/logbook-{jenis}/{id_usulan}/isi-logbook` (multipart) |
| Edit entri | `POST .../isi-logbook/{entry_id}` + `_method=PATCH` |

Field **kegiatan**: `kegiatan_yg_dilakukan`, `persentase_capaian`,
`menit_pelaksanaan`, `tgl_pelaksanaan` (YYYY-MM-DD), `berkas_catatan_harian[]`.

Field **keuangan**: `keterangan`, `tgl_transaksi` (YYYY-MM-DD), `satuan`,
`harga_satuan`, `qty`, `total`, `berkas_catatan_keuangan[]`.

### Endpoint dosen

```
GET  /api/user                                   -> active_perans[].kd_kelompok_peran ("DP")
GET  /api/dosen/usulan | /api/dosen/logbook-{jenis}
GET  /api/dosen/logbook-{jenis}/{id_usulan}/isi-logbook?page=N     (per_page dipaksa 10)
POST /api/dosen/logbook-{jenis}/{id_usulan}/isi-logbook/{entry_id}?status_validasi=1|-1
     multipart: _method=PUT        (1 = setujui, -1 = tolak)
```

## Catatan

- **OTP**: sebagian akun minta OTP email saat login. Akun yang dites tidak.
  Kalau akunmu minta OTP, login manual di web lalu pakai `client.set_token(token)`.
- **Berkas**: endpoint menerima PDF/DOCX/gambar, boleh banyak file. Kalau logbook
  mewajibkan lampiran, isi field berkas saat menambah entri.
- File `.env`, database, dan `uploads/` di-gitignore.

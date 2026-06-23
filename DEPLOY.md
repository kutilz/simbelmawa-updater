# Deploy ke Google Cloud — GCP Always Free e2-micro ($0)

App diakses online oleh tim (5 orang) pakai **VM gratis selamanya** + Docker +
Caddy (HTTPS otomatis). Stack ini stateful (SQLite + uploads + token di memori),
makanya **VM**, bukan Cloud Run/serverless. **Tanpa rewrite** — app yang sudah ada
langsung jalan.

## Syarat biar benar-benar GRATIS (jangan sampai salah)

Always Free hanya berlaku kalau **SEMUA** ini terpenuhi:
- Mesin **`e2-micro`** (bukan e2-small) — 1 unit saja per akun.
- Region **`us-central1`** / `us-west1` / `us-east1` (Jakarta TIDAK gratis).
- Boot disk **`pd-standard` ≤ 30 GB** (default `pd-balanced` itu BERBAYAR — wajib di-set).

> ⚠️ Satu biaya kecil yang tetap ada: sejak 2024 GCP menagih **IPv4 publik in-use**
> (~$3/bln ≈ Rp45rb). Jadi praktiknya "VM gratis + ~Rp45rb/bln buat IP". Mau benar-benar
> $0 tanpa IP publik? Lihat bagian "Tanpa IP publik" di bawah.
>
> Tradeoff region US: tiap panggilan ke server Simbelmawa nambah ~200ms. Buat ngisi
> logbook (bukan app real-time) nggak kerasa.

---

## 1. Buat VM (free-tier)

Lewat `gcloud` (atau Console → Compute Engine → Create Instance dengan nilai sama):

```bash
gcloud compute instances create simbelmawa-logbook \
  --zone=us-central1-a \
  --machine-type=e2-micro \
  --image-family=debian-12 --image-project=debian-cloud \
  --boot-disk-size=20GB --boot-disk-type=pd-standard \
  --tags=http-server,https-server
```

Tag `http-server`/`https-server` otomatis kebuka port 80/443 di firewall default GCP.

## 2. Static IP (opsional tapi disarankan)

IP publik tetap ditagih baik ephemeral maupun static, jadi sekalian pakai static biar
hostname `sslip.io` nggak berubah saat VM di-restart:

```bash
gcloud compute addresses create simbelmawa-ip --region=us-central1
gcloud compute addresses describe simbelmawa-ip --region=us-central1 --format='value(address)'
# tempel ke VM:
gcloud compute instances delete-access-config simbelmawa-logbook --zone=us-central1-a --access-config-name="External NAT"
gcloud compute instances add-access-config   simbelmawa-logbook --zone=us-central1-a --address=<IP_DI_ATAS>
```

Misal IP = `34.66.10.20`. Domain gratis ber-HTTPS: **`34-66-10-20.sslip.io`**
(ganti titik jadi strip). Caddy otomatis ambil sertifikat Let's Encrypt buat domain itu.

## 3. Masuk VM, taruh kode

```bash
gcloud compute ssh simbelmawa-logbook --zone=us-central1-a
```

Lalu taruh kodenya. Dua cara:

```bash
# A) kalau sudah di Git:
git clone <repo-kamu> simbelmawa-updater && cd simbelmawa-updater

# B) atau dari laptop, scp folder ini ke VM (jalankan di laptop, bukan di VM):
#    gcloud compute scp --recurse ./simbelmawa-updater simbelmawa-logbook:~ --zone=us-central1-a
```

## 4. Isi .env

```bash
cp .env.example .env
nano .env
```

```ini
# Opsional: dipakai CLI + prefill username form login. Login web per-akun.
SIMBELMAWA_USERNAME=001034-2401479
SIMBELMAWA_PASSWORD=<password-akun-cli>
SECRET_KEY=<hasil: python3 -c "import secrets;print(secrets.token_hex(32))">
SITE_ADDRESS=34-66-10-20.sslip.io                   # IP VM, titik -> strip
```

> 🔒 Gerbangnya adalah **login Simbelmawa per-akun**: tanpa akun valid, semua halaman
> dialihkan ke `/login`, jadi URL tidak kebuka untuk publik. **Set `SECRET_KEY` tetap**
> (jangan dikosongkan saat online) — selain tanda tangan cookie, ia juga mengenkripsi
> password "Ingat saya"; kalau berubah tiap deploy, sesi tersimpan jadi tak terbaca.

## 5. Jalankan skrip provisioning (tanpa Docker)

```bash
bash deploy/setup.sh
```

Skrip ini otomatis: bikin Python venv + install deps, daftarkan **systemd service**
`simbelmawa` (uvicorn jalan lokal di `127.0.0.1:8000`, auto-restart & auto-start saat
VM boot), lalu pasang **Caddy** sebagai reverse proxy + HTTPS otomatis.

Buka **https://34-66-10-20.sslip.io** → masukkan password tim → pakai.
Sertifikat HTTPS muncul ~30 detik (butuh port 80 kebuka untuk verifikasi Let's Encrypt).

---

## Operasional (systemd, bukan Docker)

```bash
sudo systemctl status simbelmawa      # cek hidup/mati
sudo journalctl -u simbelmawa -f      # lihat log app
sudo journalctl -u caddy -f           # lihat log HTTPS/Caddy
sudo systemctl restart simbelmawa     # restart app

# Update setelah ganti kode:
git pull                              # atau scp ulang
./.venv/bin/pip install -r requirements.txt
sudo systemctl restart simbelmawa

# Backup data (DB + uploads ada di folder ./data):
tar czf ~/backup-$(date +%F).tgz -C data .
```

## Pindah ke domain asli (opsional)

1. Beli domain (`.my.id` murah, atau Cloudflare Registrar).
2. Bikin **A record** `logbook.domainku → <IP VM>`.
3. Ubah `SITE_ADDRESS=logbook.domainku` di `.env`, lalu jalankan `bash deploy/setup.sh` lagi.

## Tanpa IP publik (benar-benar $0)

Kalau mau hilangkan biaya ~Rp45rb/bln IPv4, jangan kasih VM IP publik — akses lewat
terowongan privat. Dua cara:

- **Cloudflare Tunnel** (butuh domain yang didaftarkan di Cloudflare, plan gratis):
  jalankan `cloudflared` di VM (point ke `127.0.0.1:8000`), app diekspos di
  `https://logbook.domainmu.com` tanpa buka port apa pun. Caddy nggak dipakai
  (Cloudflare yang urus HTTPS) — cukup service `simbelmawa` saja.
- **Tailscale**: install di VM + di 5 perangkat tim, akses via IP Tailscale. Nol port
  publik. (Cek batas user plan gratis Tailscale untuk 5 orang.)

Dengan salah satu ini, di `gcloud` buat VM tambahkan `--no-address` (tanpa IP publik).

## Catatan keamanan

- Gerbangnya **login Simbelmawa per-akun**: tiap anggota masuk dengan akunnya sendiri, jadi tak ada password bersama yang bocor-prone. Token Simbelmawa (5 jam) auto-refresh selama sesi.
- **"Ingat saya"** menyimpan password terenkripsi (Fernet, kunci dari `SECRET_KEY`) di `data/` supaya sesi pulih setelah restart. Jaga `SECRET_KEY` rahasia & stabil; `data/secret.key` (fallback bila `SECRET_KEY` kosong) jangan di-commit. DB berisi password terenkripsi — lindungi volume `DATA_DIR`.
- Mau lebih ketat lagi: batasi firewall GCP ke rentang IP kampus/tim, atau pakai Tailscale dan jangan buka 80/443 publik sama sekali.

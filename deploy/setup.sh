#!/usr/bin/env bash
#
# Provisioning TANPA Docker untuk Debian 12 (GCP e2-micro).
# Pasang: Python venv + uvicorn (systemd) + Caddy native (HTTPS otomatis).
#
# Pakai (di dalam VM, dari folder project):
#     bash deploy/setup.sh
#
# Aman dijalankan ulang (idempotent): update deps + restart service.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
SVC_USER="$(whoami)"

echo "==> Project: $APP_DIR (user: $SVC_USER)"

# --- 0. .env wajib ada & terisi -------------------------------------------
if [ ! -f .env ]; then
  cp .env.example .env
  echo "!! .env baru dibuat. Edit dulu (SECRET_KEY, SITE_ADDRESS,"
  echo "   SIMBELMAWA_USERNAME/PASSWORD opsional), lalu jalankan skrip ini lagi."
  exit 1
fi
get_env() { grep -E "^$1=" .env | head -1 | cut -d= -f2-; }
SITE_ADDRESS="$(get_env SITE_ADDRESS)"
SECRET_KEY="$(get_env SECRET_KEY)"
[ -z "$SITE_ADDRESS" ] && { echo "!! SITE_ADDRESS kosong di .env"; exit 1; }
[ -z "$SECRET_KEY" ] && echo "!! PERINGATAN: SECRET_KEY kosong -> dibuat otomatis ke data/secret.key. Set tetap di .env kalau data/ tak persisten antar-deploy."
echo "   Gerbang akses = login Simbelmawa per-akun (tiap anggota login sendiri)."

# --- 1. dependencies sistem ------------------------------------------------
echo "==> apt: python, venv, caddy prerequisites"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ca-certificates curl \
  debian-keyring debian-archive-keyring apt-transport-https gnupg

# --- 2. venv + python deps -------------------------------------------------
echo "==> venv + pip install"
[ -d .venv ] || python3 -m venv .venv
./.venv/bin/pip install --upgrade pip -q
./.venv/bin/pip install -r requirements.txt -q

# --- 3. systemd service buat uvicorn (lokal di :8000) ----------------------
echo "==> systemd: simbelmawa.service"
sudo tee /etc/systemd/system/simbelmawa.service >/dev/null <<EOF
[Unit]
Description=Simbelmawa Logbook Sync
After=network.target

[Service]
User=$SVC_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
Environment=DATA_DIR=$APP_DIR/data
ExecStart=$APP_DIR/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now simbelmawa
sudo systemctl restart simbelmawa

# --- 4. Caddy native (HTTPS otomatis) --------------------------------------
if ! command -v caddy >/dev/null 2>&1; then
  echo "==> install Caddy"
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y caddy
fi

echo "==> tulis /etc/caddy/Caddyfile (domain: $SITE_ADDRESS)"
sed "s|{\$SITE_ADDRESS}|$SITE_ADDRESS|g" Caddyfile | sudo tee /etc/caddy/Caddyfile >/dev/null
sudo systemctl restart caddy

echo ""
echo "==> SELESAI."
echo "    App  : https://$SITE_ADDRESS  (sertifikat HTTPS muncul ~30 detik)"
echo "    Log  : sudo journalctl -u simbelmawa -f"
echo "    Caddy: sudo journalctl -u caddy -f"

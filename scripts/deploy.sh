#!/bin/bash
# Deploy/konvergensi stack ZTD produksi, dengan gerbang health check.
#   - docker-compose.yml          -> ztd-db, ztd-mqtt
#     (+ docker-compose.mqtt-expose.yml bila ada: override yang membuka port 1883 untuk Raspberry Pi.
#      Tanpa override itu, recreate ztd-mqtt MENUTUP 1883 dan semua Pi putus.)
#   - docker-compose.prod-app.yml -> ztd-backend, ztd-nginx
# Exit 0 hanya jika health check lolos. Kalau gagal: exit 1 dan TIDAK mencetak "COMPLETED".
# Ini tidak mengganti image backend. Untuk image baru: ubah tag di docker-compose.prod-app.yml dulu.
# Rollback: kembalikan tag image sebelumnya lalu jalankan script ini lagi.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROD_APP=docker-compose.prod-app.yml
RETRIES=${DEPLOY_HEALTH_RETRIES:-9}      # x 10 detik
die(){ echo "ERROR: $*" >&2; exit 1; }

echo "======================================"
echo "          ZTD DEPLOYMENT"
echo "======================================"
cd "$PROJECT_DIR"
[ -f docker-compose.yml ] && [ -f "$PROD_APP" ] || die "butuh docker-compose.yml dan $PROD_APP di $PROJECT_DIR"
MAIN=(-f docker-compose.yml)
MQTT_EXPOSE=docker-compose.mqtt-expose.yml
if [ -f "$MQTT_EXPOSE" ]; then
  MAIN+=(-f "$MQTT_EXPOSE")
  echo "Catatan: memakai override $MQTT_EXPOSE (port MQTT untuk Pi tetap terbuka)."
fi

echo; echo "[1/4] Validasi konfigurasi compose..."
docker compose "${MAIN[@]}" config -q || die "docker-compose.yml (beserta override) tidak valid"
docker compose -f "$PROD_APP" config -q || die "$PROD_APP tidak valid"
echo "✅ Konfigurasi valid"

echo; echo "[2/4] Menjalankan service (hanya yang dikelola masing-masing file)..."
docker compose "${MAIN[@]}" up -d ztd-db ztd-mqtt
docker compose -f "$PROD_APP" up -d ztd-backend ztd-nginx
echo "✅ Perintah up selesai"

echo; echo "[3/4] Menunggu service sehat (maks $((RETRIES*10)) detik)..."
echo; echo "[4/4] Health check..."
out=""; rc=1
for i in $(seq 1 "$RETRIES"); do
  set +e; out=$("$PROJECT_DIR/scripts/health-check.sh" 2>&1); rc=$?; set -e
  [ "$rc" = 0 ] && break
  echo "  percobaan $i/$RETRIES: belum sehat, tunggu 10 detik..."; sleep 10
done
echo "$out"

echo
if [ "$rc" != 0 ]; then
  echo "======================================"
  echo "        DEPLOYMENT FAILED"
  echo "======================================"
  echo "Cek baris ❌ di atas. Log: docker logs <nama-container> --tail 50"
  exit 1
fi
echo "======================================"
echo "       DEPLOYMENT COMPLETED"
echo "======================================"
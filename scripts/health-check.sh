#!/bin/bash
# Pemeriksaan kesehatan stack ZTD (produksi).
#   Exit 0 = semua cek KRITIS lolos (peringatan boleh ada).  Exit 1 = ada cek kritis yang gagal.
# Folder project diambil dari lokasi script ini, tidak ada path yang di-hardcode.
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERT="$PROJECT_DIR/nginx/certs/fullchain.pem"
FAIL=0; WARN=0
ok(){ echo "✅ $1"; }
bad(){ echo "❌ $1"; FAIL=$((FAIL+1)); }
warn(){ echo "⚠️  $1"; WARN=$((WARN+1)); }
crit(){ if [ "$1" = 0 ]; then ok "$2"; else bad "$2"; fi; }
soft(){ if [ "$1" = 0 ]; then ok "$2"; else warn "$2"; fi; }
http_code(){ curl -sk -o /dev/null -w '%{http_code}' --max-time 5 "$1" 2>/dev/null || true; }

echo "======================================"
echo "          ZTD HEALTH CHECK"
echo "======================================"
echo "-- Kritis (gagal = exit 1)"
systemctl is-active --quiet docker; crit $? "Docker"
for c in ztd-db ztd-mqtt ztd-backend; do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$c" 2>/dev/null)" = healthy ]; crit $? "$c (healthy)"
done
[ "$(docker inspect -f '{{.State.Running}}' ztd-nginx 2>/dev/null)" = true ]; crit $? "ztd-nginx (running)"
body=$(curl -fsS --max-time 5 http://localhost:8000/health 2>/dev/null)
echo "$body" | grep -Eq '"status" *: *"healthy"' && echo "$body" | grep -Eq '"database" *: *"connected"'
crit $? "API /health (status healthy, database connected)"
[ "$(http_code http://localhost:8000/api/v1/devices)" = 200 ]; crit $? "API /api/v1/devices"
[ "$(http_code https://localhost/)" = 200 ]; crit $? "Nginx HTTPS :443"
[ "$(http_code https://localhost/api/v1/devices)" = 200 ]; crit $? "Nginx -> backend (/api/v1/devices lewat HTTPS)"
if [ -f "$CERT" ]; then
  openssl x509 -in "$CERT" -noout -checkend 0 >/dev/null 2>&1; crit $? "Sertifikat TLS belum kedaluwarsa"
else
  bad "Sertifikat TLS tidak ditemukan ($CERT)"
fi

echo "-- Peringatan (tidak menggagalkan)"
if [ -f "$PROJECT_DIR/docker-compose.mqtt-expose.yml" ]; then
  ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE ':1883$'
  soft $? "Port MQTT 1883 terbuka untuk Pi (override mqtt-expose aktif)"
fi
case "$(http_code http://localhost/)" in 200|301|302|308) ok "HTTP :80 menjawab";; *) warn "HTTP :80 tidak menjawab";; esac
systemctl is-active --quiet ztd-watchdog; soft $? "Watchdog (ztd-watchdog) aktif"
systemctl is-active --quiet ztd-backup.timer; soft $? "Timer backup (ztd-backup.timer) aktif"
if [ -f "$CERT" ]; then
  openssl x509 -in "$CERT" -noout -checkend 1209600 >/dev/null 2>&1; soft $? "Sertifikat TLS masih > 14 hari"
fi
find "$PROJECT_DIR/backups" -maxdepth 1 -type f -name 'ztd-db_*.sql' -mmin -2160 2>/dev/null | grep -q .
soft $? "Backup DB terakhir < 36 jam"
used=$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9'); [ "${used:-100}" -lt 85 ]; soft $? "Disk / terpakai ${used:-?}% (batas 85%)"
{ systemctl is-active --quiet ssh || systemctl is-active --quiet ssh.socket; }; soft $? "SSH aktif"
systemctl is-active --quiet tailscaled; soft $? "Tailscale aktif"
ufw_out=$(sudo -n ufw status 2>/dev/null)
if [ -z "$ufw_out" ]; then warn "UFW tidak bisa dicek (butuh sudo tanpa password)"
elif echo "$ufw_out" | grep -q "Status: active"; then ok "UFW aktif"
else warn "UFW nonaktif"; fi

echo "======================================"
if [ "$FAIL" -gt 0 ]; then echo "HASIL: GAGAL ($FAIL cek kritis gagal, $WARN peringatan)"; exit 1; fi
echo "HASIL: SEHAT ($WARN peringatan)"
exit 0
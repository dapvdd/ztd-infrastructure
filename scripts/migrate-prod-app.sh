#!/bin/bash
# Pindahkan ztd-backend / ztd-nginx produksi dari container manual ke compose (docker-compose.prod-app.yml).
# Container lama TIDAK dihapus: dinamai <nama>-old dan dihentikan, jadi rollback = rename balik + start.
# Pakai dari ~/ztd-infrastructure:  bash scripts/migrate-prod-app.sh backend|nginx|all
set -u
F=docker-compose.prod-app.yml
NET=ztd-infrastructure_ztd-network
WHAT=${1:-}
die(){ echo "ERROR: $*" >&2; exit 1; }
case "$WHAT" in backend|nginx|all) ;; *) die "pakai: bash scripts/migrate-prod-app.sh backend|nginx|all";; esac
[ -f docker-compose.yml ] && [ -f "$F" ] || die "jalankan dari ~/ztd-infrastructure (butuh docker-compose.yml dan $F)"
[ -f .env ] || die ".env tidak ada"

# ---------- preflight (belum menyentuh apa pun) ----------
docker network inspect "$NET" >/dev/null 2>&1 || die "network $NET tidak ada"
docker compose -f "$F" config -q || die "$F tidak valid"
need=()
[ "$WHAT" != nginx ] && need+=(backend)
[ "$WHAT" != backend ] && need+=(nginx)
for s in "${need[@]}"; do
  docker inspect "ztd-$s" >/dev/null 2>&1 || die "container ztd-$s tidak ada"
  docker inspect "ztd-$s-old" >/dev/null 2>&1 && die "ztd-$s-old sudah ada (sisa migrasi sebelumnya). Periksa dulu, hapus manual kalau sudah tidak perlu."
done
if [ "$WHAT" != nginx ]; then
  [ "$(docker inspect -f '{{.Config.Image}}' ztd-backend)" = "ztd-backend:sprint5-auth" ] \
    || die "ztd-backend produksi bukan image sprint5-auth. Compose ini ditulis untuk image itu, hentikan dan cek."
  docker image inspect ztd-backend:sprint5-auth >/dev/null 2>&1 || die "image sprint5-auth tidak ada"
fi
if [ "$WHAT" != backend ]; then
  [ -f nginx/default.conf ] && [ -f nginx/.htpasswd ] && [ -f nginx/provisioning-v2.location.conf ] \
    && [ -f nginx/certs/fullchain.pem ] && [ -f nginx/certs/privkey.pem ] && [ -d ../ztd-dashboard/dist ] \
    || die "file nginx belum lengkap (default.conf, .htpasswd, provisioning-v2.location.conf, certs/*.pem, ../ztd-dashboard/dist)"
fi

# ---------- catatan konfigurasi lama (berisi secret: hanya bisa dibaca user ini) ----------
( umask 077; docker inspect ztd-backend ztd-nginx > "$HOME/ztd-prod-inspect-$(date +%Y%m%d-%H%M%S).json" 2>/dev/null )
echo "Konfigurasi lama disimpan di $HOME/ztd-prod-inspect-*.json (mode 600, jangan di-commit)"

env_set(){ docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" | grep -E '^(API_PORT|MQTT_|POSTGRES_|SERVER_HOST|ZTD_)' | sort -u; }

rollback(){
  local s=$1
  echo "ROLLBACK ztd-$s: hapus yang baru, aktifkan lagi yang lama"
  docker compose -f "$F" rm -sf "ztd-$s" >/dev/null 2>&1
  docker rename "ztd-$s-old" "ztd-$s" && docker start "ztd-$s" >/dev/null
}

verify_backend(){
  local keys code
  keys=$(diff <(env_set ztd-backend-old) <(env_set ztd-backend) | grep -E '^[<>]' | sed -E 's/^[<>] ([^=]*)=.*/\1/' | sort -u | tr '\n' ' ')
  [ -z "$keys" ] || { echo "Environment berbeda di: $keys"; return 1; }
  for _ in $(seq 1 20); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://localhost:8000/health)
    [ "$code" = 200 ] && break; sleep 2
  done
  [ "$code" = 200 ] || { echo "/health = $code"; return 1; }
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://localhost:8000/api/v1/devices)
  [ "$code" = 200 ] || { echo "/api/v1/devices = $code"; return 1; }
}

verify_nginx(){
  local code
  for _ in $(seq 1 15); do
    code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 3 https://localhost/)
    [ "$code" = 200 ] && break; sleep 2
  done
  [ "$code" = 200 ] || { echo "https://localhost/ = $code"; return 1; }
  code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 https://localhost/api/v1/devices)
  [ "$code" = 200 ] || { echo "https://localhost/api/v1/devices = $code"; return 1; }
}

migrate(){
  local s=$1 v=$2
  echo; echo "== ztd-$s: yang lama dihentikan (jadi ztd-$s-old), yang baru naik dari compose"
  docker rename "ztd-$s" "ztd-$s-old" || die "rename gagal"
  docker stop "ztd-$s-old" >/dev/null || { docker rename "ztd-$s-old" "ztd-$s"; die "stop gagal, tidak ada yang berubah"; }
  if ! docker compose -f "$F" up -d "ztd-$s"; then rollback "$s"; echo "GAGAL naik, dikembalikan."; return 1; fi
  if ! $v; then rollback "$s"; echo "GAGAL verifikasi, dikembalikan."; return 1; fi
  echo "OK: ztd-$s sekarang dikelola compose. Yang lama masih ada (berhenti) sebagai ztd-$s-old."
  echo "    Hapus setelah beberapa hari aman:  docker rm ztd-$s-old"
}

if [ "$WHAT" != backend ]; then
  docker tag "$(docker inspect -f '{{.Image}}' ztd-nginx)" nginx:prod-current || die "gagal tag image nginx"
fi
case "$WHAT" in
  backend) migrate backend verify_backend ;;
  nginx)   migrate nginx verify_nginx ;;
  all)     migrate backend verify_backend && migrate nginx verify_nginx ;;
esac
rc=$?
echo; docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" | grep -E "NAMES|^ztd-(backend|nginx|db|mqtt)"
exit $rc
#!/bin/bash
# Tes restore backup DB ke database SEMENTARA: container terpisah, tanpa port ke host, dihapus setelah selesai.
# TIDAK menyentuh ztd-db produksi (hanya dibaca untuk membandingkan jumlah baris).
# Pakai dari ~/ztd-infrastructure:   bash scripts/test-restore.sh [backups/ztd-db_xxx.sql]
set -u
CT=ztd-restore-test
die(){ echo "ERROR: $*" >&2; exit 1; }
[ -f docker-compose.yml ] && [ -f .env ] || die "jalankan dari ~/ztd-infrastructure"

BK=${1:-$(ls -t backups/ztd-db_*.sql 2>/dev/null | head -1)}
[ -n "$BK" ] && [ -s "$BK" ] || die "file backup tidak ketemu atau kosong (cari: backups/ztd-db_*.sql)"
envval(){ grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '\r' | tr -d '"' | tr -d "'"; }
U=$(envval POSTGRES_USER); D=$(envval POSTGRES_DB)
[ -n "$U" ] && [ -n "$D" ] || die "POSTGRES_USER / POSTGRES_DB tidak ada di .env"
IMG=$(docker inspect -f '{{.Config.Image}}' ztd-db 2>/dev/null) || die "container ztd-db tidak ada"
docker inspect "$CT" >/dev/null 2>&1 && die "$CT sudah ada (sisa tes sebelumnya). Hapus: docker rm -f $CT"

ERR=$(mktemp)
cleanup(){ docker rm -f "$CT" >/dev/null 2>&1; rm -f "$ERR"; }
trap cleanup EXIT

PW=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)
echo "Backup : $BK ($(du -h "$BK" | cut -f1))"
echo "Image  : $IMG (sama dengan produksi)"
docker run -d --name "$CT" -e POSTGRES_USER="$U" -e POSTGRES_DB="$D" -e POSTGRES_PASSWORD="$PW" "$IMG" >/dev/null \
  || die "gagal menjalankan DB sementara"

echo "Menunggu DB sementara siap..."
for _ in $(seq 1 60); do
  docker logs "$CT" 2>&1 | grep -q "init process complete" && docker exec "$CT" pg_isready -U "$U" -d "$D" >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CT" pg_isready -U "$U" -d "$D" >/dev/null 2>&1 || die "DB sementara tidak siap dalam 60 detik"

echo "Restore..."
if ! docker exec -i "$CT" psql -U "$U" -d "$D" -v ON_ERROR_STOP=1 -q -o /dev/null < "$BK" 2> "$ERR"; then
  echo "GAGAL: restore berhenti karena error:"; tail -5 "$ERR"
  echo "Artinya file backup INI tidak bisa dipulihkan apa adanya."
  exit 1
fi

tables(){ docker exec "$1" psql -U "$U" -d "$D" -Atc "select table_name from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by 1"; }
count(){ docker exec "$1" psql -U "$U" -d "$D" -Atc "select count(*) from \"$2\""; }

TR=$(tables "$CT"); TP=$(tables ztd-db)
if [ "$TR" != "$TP" ]; then
  echo "GAGAL: daftar tabel hasil restore berbeda dari produksi."
  diff <(echo "$TP") <(echo "$TR") | sed 's/^</  hanya di produksi:/; s/^>/  hanya di restore  :/' | grep -E "produksi:|restore"
  exit 1
fi

echo; printf "%-22s %10s %10s\n" TABEL PRODUKSI RESTORE
total=0
while IFS= read -r t; do
  [ -n "$t" ] || continue
  p=$(count ztd-db "$t"); r=$(count "$CT" "$t")
  note=""; [ "$r" = 0 ] && [ "${p:-0}" != 0 ] && note="  <- kosong di backup"
  printf "%-22s %10s %10s%s\n" "$t" "$p" "$r" "$note"
  total=$((total + ${r:-0}))
done <<< "$TP"

echo
if [ "$total" -eq 0 ]; then
  echo "GAGAL: restore tanpa error, tapi SEMUA tabel kosong. Backup ini tidak berguna."; exit 1
fi
echo "LOLOS: backup bisa dipulihkan penuh ke DB baru tanpa error ($total baris, tabel sama dengan produksi)."
echo "Produksi lebih banyak baris itu wajar: backup diambil lebih dulu, data terus bertambah."
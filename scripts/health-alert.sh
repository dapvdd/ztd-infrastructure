#!/bin/bash
# Menjalankan health-check.sh, lalu mengirim alert ke webhook (WATCHDOG_WEBHOOK_URL) hanya pada perubahan keadaan:
#   - gagal HEALTH_ALERT_AFTER siklus berturut-turut (default 2)  -> satu alert "GAGAL" berisi cek yang gagal
#   - masih gagal tiap HEALTH_ALERT_REMIND_EVERY siklus (default 72, = 6 jam pada interval 5 menit) -> pengingat
#   - lolos lagi setelah sempat di-alert                           -> satu pesan "pulih"
# Alert dianggap terkirim hanya jika webhook membalas sukses; kalau gagal kirim, dicoba lagi di siklus berikutnya.
# Selalu exit 0 (sinyalnya adalah alert, bukan status unit systemd).
set -u
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${HEALTH_ALERT_STATE:-$HOME/.local/state/ztd-health-alert}"
THRESHOLD="${HEALTH_ALERT_AFTER:-2}"
REMIND="${HEALTH_ALERT_REMIND_EVERY:-72}"
HC="${HEALTH_CHECK_CMD:-$PROJECT_DIR/scripts/health-check.sh}"
HOST="$(hostname)"

mkdir -p "$(dirname "$STATE")"
fails=0; alerted=0
if [ -f "$STATE" ]; then read -r fails alerted < "$STATE" 2>/dev/null || true; fi
[[ "$fails" =~ ^[0-9]+$ ]] || fails=0
[[ "$alerted" =~ ^[01]$ ]] || alerted=0
[[ "$THRESHOLD" =~ ^[0-9]+$ ]] && [ "$THRESHOLD" -ge 1 ] || THRESHOLD=2
[[ "$REMIND" =~ ^[0-9]+$ ]] && [ "$REMIND" -ge 1 ] || REMIND=72

save(){ printf '%s %s\n' "$1" "$2" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"; }
send(){
  local msg="${1:0:1800}"
  if [ -z "${WATCHDOG_WEBHOOK_URL:-}" ]; then echo "[tanpa webhook] $msg"; return 0; fi
  local payload
  payload=$(python3 -c 'import json,sys; print(json.dumps({"content": sys.argv[1]}))' "$msg") || return 1
  curl -fsS --max-time 10 -H 'Content-Type: application/json' -d "$payload" "$WATCHDOG_WEBHOOK_URL" >/dev/null 2>&1
}

out=$("$HC" 2>&1); rc=$?

if [ "$rc" -eq 0 ]; then
  if [ "$alerted" = 1 ]; then
    if send "✅ [ZTD] $HOST: stack pulih, semua cek kritis lolos lagi (setelah $fails siklus gagal)."; then
      echo "pulih, pesan pemulihan terkirim"; save 0 0
    else
      echo "pulih, tapi pesan pemulihan gagal terkirim (dicoba lagi siklus berikutnya)"; save "$fails" 1
    fi
  else
    echo "sehat"; save 0 0
  fi
  exit 0
fi

fails=$((fails + 1))
bad=$(echo "$out" | grep -E '^❌' | head -10)
[ -n "$bad" ] || bad="(health-check.sh keluar dengan kode $rc tanpa baris ❌; cek: bash scripts/health-check.sh)"
echo "$out"
echo "GAGAL siklus ke-$fails (alert terkirim: $alerted)"

if [ "$alerted" = 0 ] && [ "$fails" -ge "$THRESHOLD" ]; then
  if send "🔴 [ZTD] $HOST: health check GAGAL $fails siklus berturut-turut.
$bad
Cek di server: bash scripts/health-check.sh"; then alerted=1; else echo "alert gagal terkirim, dicoba lagi siklus berikutnya"; fi
elif [ "$alerted" = 1 ] && [ $((fails % REMIND)) -eq 0 ]; then
  send "🔴 [ZTD] $HOST: health check MASIH gagal ($fails siklus berturut-turut).
$bad" || true
fi
save "$fails" "$alerted"
exit 0
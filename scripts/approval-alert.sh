#!/bin/bash
# Memberi tahu lewat webhook (WATCHDOG_WEBHOOK_URL) kalau ada device yang sudah mendaftar tapi masih PENDING
# (belum di-approve) lebih dari APPROVAL_PENDING_MINUTES menit (default 10).
#   - Satu pesan berisi semua device baru yang menunggu. Device yang sama tidak dialert dua kali
#     (kuncinya device_id + waktu registrasi; kalau device daftar ulang dengan waktu baru, dialert lagi).
#   - Kalau device yang tadi dialert sudah tidak PENDING (approved/rejected/revoked/hilang) -> satu pesan "tidak lagi PENDING".
#   - Alert dianggap terkirim hanya jika webhook membalas sukses; kalau gagal kirim (atau webhook kosong), dicoba lagi siklus berikutnya.
#   - Gagal baca database -> tidak ada alert (health-check.sh yang menjaga db), hanya dicatat di journal.
# Hanya membaca database (SELECT), tidak mengubah apa pun. Tidak membaca kolom credential. Selalu exit 0.
set -u
STATE="${APPROVAL_ALERT_STATE:-$HOME/.local/state/ztd-approval-alert}"
MIN="${APPROVAL_PENDING_MINUTES:-10}"
CT="${APPROVAL_DB_CONTAINER:-ztd-db}"
HOST="$(hostname)"
[[ "$MIN" =~ ^[0-9]+$ ]] || MIN=10
LIMIT=$((MIN * 60))

SQL="SELECT device_id, extract(epoch FROM registered_at)::bigint, extract(epoch FROM (now() - registered_at))::bigint FROM provisioning_devices WHERE approval_status = 'PENDING' AND registered_at IS NOT NULL ORDER BY registered_at;"

mkdir -p "$(dirname "$STATE")"

send(){
  local msg="${1:0:1800}"
  if [ -z "${WATCHDOG_WEBHOOK_URL:-}" ]; then echo "[tanpa webhook, belum dikirim] $msg"; return 1; fi
  local payload
  payload=$(python3 -c 'import json,sys; print(json.dumps({"content": sys.argv[1]}))' "$msg") || return 1
  curl -fsS --max-time 10 -H 'Content-Type: application/json' -d "$payload" "$WATCHDOG_WEBHOOK_URL" >/dev/null 2>&1
}

human(){
  local s=$1
  if [ "$s" -lt 3600 ]; then echo "$((s / 60)) menit"
  elif [ "$s" -lt 86400 ]; then echo "$((s / 3600)) jam"
  else echo "$((s / 86400)) hari"; fi
}

errf=$(mktemp); trap 'rm -f "$errf"' EXIT
rows=$(printf '%s\n' "$SQL" | docker exec -i "$CT" sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "|" -v ON_ERROR_STOP=1' 2>"$errf")
rc=$?
if [ "$rc" -ne 0 ]; then
  echo "gagal membaca database (kode $rc): $(head -c 200 "$errf" | tr '\n' ' ')"
  exit 0
fi

declare -A seen=() pending=() pending_id=()
if [ -f "$STATE" ]; then
  while IFS= read -r k; do
    [[ "$k" =~ ^raspi-[a-z0-9-]{3,20}:[0-9]+$ ]] && seen["$k"]=1
  done < "$STATE"
fi

new_keys=(); new_lines=()
while IFS= read -r line; do
  [[ "$line" =~ ^(raspi-[a-z0-9-]{3,20})\|([0-9]+)\|([0-9]+)$ ]] || continue
  id="${BASH_REMATCH[1]}"; reg="${BASH_REMATCH[2]}"; age="${BASH_REMATCH[3]}"
  key="$id:$reg"
  pending["$key"]=1; pending_id["$id"]=1
  if [ "$age" -ge "$LIMIT" ] && [ -z "${seen[$key]:-}" ]; then
    new_keys+=("$key"); new_lines+=("- $id (sudah $(human "$age"))")
  fi
done <<< "$rows"

gone_keys=(); gone_ids=()
for k in "${!seen[@]}"; do
  [ -z "${pending[$k]:-}" ] || continue
  if [ -n "${pending_id[${k%%:*}]:-}" ]; then
    unset 'seen[$k]'   # id sama daftar ulang (waktu baru): masih PENDING, jangan kirim "selesai"
  else
    gone_keys+=("$k"); gone_ids+=("${k%%:*}")
  fi
done

if [ "${#new_keys[@]}" -gt 0 ]; then
  msg="🟡 [ZTD] $HOST: ${#new_keys[@]} device menunggu approval (PENDING):"
  for l in "${new_lines[@]}"; do msg+=$'\n'"$l"; done
  msg+=$'\n'"Selama belum di-approve, agent mereka ditolak (401) dan tidak bisa online. Approval lewat tim monitoring/dashboard."
  if send "$msg"; then
    for k in "${new_keys[@]}"; do seen["$k"]=1; done
    echo "alert terkirim: ${new_keys[*]}"
  else
    echo "alert belum terkirim, dicoba lagi siklus berikutnya"
  fi
fi

if [ "${#gone_keys[@]}" -gt 0 ]; then
  if send "✅ [ZTD] $HOST: tidak lagi PENDING: ${gone_ids[*]}. Cek status di dashboard."; then
    for k in "${gone_keys[@]}"; do unset 'seen[$k]'; done
    echo "pesan selesai terkirim: ${gone_ids[*]}"
  else
    echo "pesan selesai belum terkirim, dicoba lagi siklus berikutnya"
  fi
fi

if [ "${#new_keys[@]}" -eq 0 ] && [ "${#gone_keys[@]}" -eq 0 ]; then
  echo "tidak ada perubahan (PENDING terdaftar: ${#pending[@]}, sudah dialert: ${#seen[@]})"
fi

for k in "${!seen[@]}"; do printf '%s\n' "$k"; done > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
exit 0
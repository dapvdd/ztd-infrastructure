#!/bin/bash
# Pasang timer systemd: jalankan scripts/health-alert.sh tiap 5 menit.
# Pakai dari ~/ztd-infrastructure:   bash scripts/install-health-timer.sh
# Webhook dibaca dari file env yang sama dengan watchdog (default ~/ztd-orchestrator/watchdog.env);
# webhook TIDAK ditulis ke unit dan tidak dicetak.
set -u
SUDO="${SUDO-sudo}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
ENVFILE="${WATCHDOG_ENV:-$HOME/ztd-orchestrator/watchdog.env}"
die(){ echo "ERROR: $*" >&2; exit 1; }
[ -f docker-compose.yml ] || die "jalankan dari ~/ztd-infrastructure"
P="$(pwd)"; U="$(id -un)"; STATE="$HOME/.local/state/ztd-health-alert"
[ -f scripts/health-check.sh ] && [ -f scripts/health-alert.sh ] || die "scripts/health-check.sh dan scripts/health-alert.sh harus ada dulu"
command -v python3 >/dev/null && command -v curl >/dev/null || die "python3 dan curl diperlukan"
bash -n scripts/health-alert.sh && bash -n scripts/health-check.sh || die "sintaks script bermasalah"
mkdir -p "$(dirname "$STATE")"

if [ -f "$ENVFILE" ] && grep -q '^WATCHDOG_WEBHOOK_URL=.\+' "$ENVFILE"; then
  echo "Webhook: terbaca dari $ENVFILE (alert akan dikirim ke sana)"
else
  echo "PERINGATAN: WATCHDOG_WEBHOOK_URL belum diisi di $ENVFILE. Timer tetap jalan, tapi alert hanya masuk journal."
fi

stamp="$(date +%Y%m%d-%H%M%S)"
for f in ztd-health.service ztd-health.timer; do
  [ -f "$SYSTEMD_DIR/$f" ] && $SUDO cp "$SYSTEMD_DIR/$f" "$SYSTEMD_DIR/$f.bak-$stamp"
done
svc=$(mktemp); tmr=$(mktemp); trap 'rm -f "$svc" "$tmr"' EXIT
cat > "$svc" << UNIT
[Unit]
Description=ZTD stack health check dan alert
After=docker.service network-online.target

[Service]
Type=oneshot
User=$U
WorkingDirectory=$P
EnvironmentFile=-$ENVFILE
Environment=HEALTH_ALERT_STATE=$STATE
ExecStart=/bin/bash $P/scripts/health-alert.sh
TimeoutStartSec=90
NoNewPrivileges=true
PrivateTmp=true
UNIT
cat > "$tmr" << UNIT
[Unit]
Description=Jalankan health check ZTD tiap 5 menit

[Timer]
OnBootSec=3min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT
$SUDO install -m 644 "$svc" "$SYSTEMD_DIR/ztd-health.service" || die "gagal menulis unit service"
$SUDO install -m 644 "$tmr" "$SYSTEMD_DIR/ztd-health.timer" || die "gagal menulis unit timer"

if [ -z "${SKIP_SYSTEMCTL:-}" ]; then
  $SUDO systemctl daemon-reload || die "daemon-reload gagal"
  $SUDO systemctl enable --now ztd-health.timer || die "enable timer gagal"
  echo "Menjalankan sekali untuk verifikasi..."
  $SUDO systemctl start ztd-health.service
  sleep 3
  journalctl -u ztd-health.service -n 6 --no-pager 2>/dev/null | tail -6
  echo; systemctl list-timers ztd-health.timer --no-pager 2>/dev/null | head -3
fi
echo "Terpasang. Cek kapan saja: journalctl -u ztd-health.service -n 20 --no-pager"
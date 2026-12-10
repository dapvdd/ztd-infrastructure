# Implementation Plan: Raspberry Pi Edge Gateway Provisioning (ZTD Agent V2 + Mosquitto + HubBrain V5)

**Plan ID:** `PLAN-2026-11-25-PI-EDGE`  
**Status:** `DRAFT / READY FOR REVIEW`  
**Tanggal:** 2026-11-25  
**Target Target Hardware Uji:** `ztd1@10.33.79.89` (Debian GNU/Linux `aarch64`, Raspberry Pi)  
**Baseline Repositories:**
- `ztd-infrastructure`: branch `sprint5/auth-central-rbac` @ `e01d1ed1e4a91cbb4ad2ea1429cf918304d77b04`
- `mochmizan/proyek-monitoring-dtedi`: branch `main` @ `404a124b5c62ea6bd946530f209ea2d92d7d9755`

**Dokumen Rujukan:**
- [docs/DUAL-SERVER-CONTRACT.md](../../DUAL-SERVER-CONTRACT.md)
- [docs/MONITORING-CREDENTIAL-REQUIREMENTS.md](../../MONITORING-CREDENTIAL-REQUIREMENTS.md)
- [docs/PI-INSTALLATION-RUNBOOK.md](../../PI-INSTALLATION-RUNBOOK.md)
- Monitoring upstream: `hub/AGENTS.md`, `deploy/hubbrain.service`, `mosquitto/config/mosquitto.conf`

---

## 0. Aturan Traceability Perubahan Kode

Setiap perubahan kode, konfigurasi, atau test yang berasal dari plan ini **wajib** menyertakan ID Task (`PI-PROV-01` .. `PI-PROV-06`):
1. **Commit message:** `<type>(<scope>): <ringkasan> [PI-PROV-XX]` (contoh: `feat(bootstrap): install mosquitto and hubbrain on pi [PI-PROV-03]`).
2. **Komentar kode (jika menyentuh logika non-trivial):** cantumkan `# Ref: PLAN-2026-11-25-PI-EDGE / PI-PROV-XX`.
3. **Update checklist di dokumen ini:** setiap task yang selesai diperbarui statusnya (`[x]`) beserta commit SHA dan ringkasan bukti verifikasi/test pada bagian **Execution Log** di bawah.

---

## 1. Peran, Posisi, dan Batas Wewenang Sistem (*Dual-Server Architecture*)

Sistem memiliki **4 komponen/aktor terpisah** dengan pemisahan wewenang ketat (*Least Privilege & Fault Isolation*):

| Komponen / Aktor | Posisi & Alamat | Peran & Tanggung Jawab Utama | Batas Wewenang (Yang **TIDAK** Boleh Dilakukan) |
|---|---|---|---|
| **1. VPS Provisioning (ZTD — Tim Kita)** | LAN `10.33.102.142`, Tailscale `100.105.163.126`, TLS DNS `vps-zerotouchdeployment.tail8abd21.ts.net` | • Generate `bootstrap-pi.sh` terautentikasi admin.<br>• Mengelola identitas `ZTD_DEVICE_ID` (`raspi-*`), enrollment password, approval status Pi (`PENDING` → `APPROVED`).<br>• Mengirim manifest konfigurasi **non-secret** (`hub_config`: `hub_id`, `server_url`, `mqtt_host`, `mqtt_port`). | • **TIDAK** menjalankan MQTT broker untuk sensor lapangan.<br>• **TIDAK** menyimpan/menerbitkan `HUB_KEY` maupun `MQTT_PASS`.<br>• **TIDAK** menerima data telemetri sensor atau mengelola whitelist MAC ESP. |
| **2. Raspberry Pi Edge Gateway** | Target uji `ztd1@10.33.79.89` (menjalankan 3 unit terisolasi) | • **`mosquitto.service`**: Satu-satunya MQTT broker (port `1883`, auth wajib). Menerima publish sensor (`hs109rs/#`) dan mengirim downlink command ke ESP.<br>• **`ztd-agent-v2.service` (user `ztd`)**: Klien provisioning ke VPS ZTD, menggabungkan manifest `hub_config` dengan secret lokal (`/etc/ztd/agent.env`) menjadi `/etc/ztd/hubbrain.env`.<br>• **`hubbrain.service` (user `hubadmin`, source hanya `hub/`)**: Edge filter (whitelist + deadband RBE), buffer SQLite WAL (`/var/lib/hubbrain/edge_cache.db`), forwarder HTTPS ke VPS Monitoring, & command poller. | • User `ztd` **TIDAK** boleh punya akses `sudo` tanpa batas.<br>• User `hubadmin` **TIDAK** boleh menulis ke direktori kode `/opt/hubbrain` (hanya read; write hanya ke `/var/lib/hubbrain`).<br>• `hub/main.py` gagal start jika `HUB_KEY` atau `MQTT_PASS` kosong/default lemah. |
| **3. VPS Monitoring (HubGate V5 — Tim Monitoring)** | Server terpisah (`mochmizan/proyek-monitoring-dtedi`, mis. `100.108.98.30` / `10.33.102.172`) | • Otoritas tunggal penerbitan `HUB_ID` & `HUB_KEY` dan approval hub.<br>• Sumber whitelist perangkat resmi (`GET /api/devices`).<br>• Penerima telemetri (`POST /api/iot`), laporan perangkat tak dikenal (`POST /api/iot/unapproved`), dan penyedia antrean command (`GET /api/hub/commands`). | • **TIDAK** mengakses database ZTD Provisioning.<br>• **TIDAK** mengelola OS/jaringan/systemd di Raspberry Pi. |
| **4. Node Sensor ESP (TS / ATS / AC)** | Perangkat IoT di lapangan | • Publish data sensor ke Mosquitto Pi (`hs109rs/<type>/data`) dan subscribe command downlink (`{hub_name}/{dev_type}/command`). | • Kredensial Wi-Fi & MQTT di-flash via USB (`secrets.h`); tidak di-provision OTA oleh ZTD. |

---

## 2. Alur Kerja Sistem End-to-End

### 2.1 Diagram Topologi & Pemisahan Jalur

```mermaid
flowchart LR
    ESP["ESP Nodes (TS/ATS/AC)"] -->|"MQTT :1883 (user/pass)<br/>hs109rs/#"| MQTT["mosquitto.service<br/>(Hanya di Raspberry Pi)"]
    MQTT <-->|"Loopback :1883"| HUB["hubbrain.service<br/>(User: hubadmin, kode: /opt/hubbrain dari folder hub/)"]
    HUB -->|"SQLite WAL"| WAL[("/var/lib/hubbrain/edge_cache.db")]
    HUB -->|"HTTPS + TLS cert.crt<br/>X-Hub-ID & X-Hub-Key"| MON["VPS Monitoring (HubGate V5)"]

    ZTD["ztd-agent-v2.service<br/>(User: ztd)"] -->|"HTTPS Basic Auth<br/>register/status/manifest"| PROV["VPS Provisioning (ZTD)<br/>vps-zerotouchdeployment.tail8abd21.ts.net"]
    AGENTENV[("/etc/ztd/agent.env<br/>0600 ztd:ztd<br/>ZTD_DEVICE_PASSWORD, ZTD_HUB_KEY, ZTD_MQTT_PASS")] -->|"Read"| ZTD
    ZTD -->|"Atomic Write (0600)"| HUBENV[("/etc/ztd/hubbrain.env")]
    HUBENV -.->|"systemd PathModified<br/>EnvironmentFile"| HUB
```

### 2.2 Urutan Alur Provisioning & Runtime

1. **Fase 0 — Persiapan Identitas & Secret (Out-of-Band):**
   - Admin ZTD melakukan *enroll* device `raspi-<id>` di VPS Provisioning → menghasilkan `ZTD_DEVICE_PASSWORD`.
   - Admin Monitoring mendaftarkan `HUB_ID` dan menerbitkan `HUB_KEY` (64 hex) di HubGate V5 + menyediakan `cert.crt` server Monitoring.
2. **Fase 1 — Bootstrap Raspberry Pi (Sekali Jalan oleh Teknisi):**
   - Admin ZTD men-download `bootstrap-pi.sh` dari `POST /api/dashboard/v2/bootstrap/raspberry` (atau `/api/v1/bootstrap/raspberry`).
   - Skrip dijalankan sebagai root (`sudo bash bootstrap-pi.sh`) di Pi:
     - Konfigurasi jaringan (`nmcli`) dan SSH.
     - Install & kunci **Mosquitto lokal** (`/etc/mosquitto/conf.d/ztd.conf`, `allow_anonymous false`, `/etc/mosquitto/passwd`).
     - Install **ZTD Agent V2** (`/opt/ztd/agent_v2.py`, `/etc/ztd/agent.env`, `ztd-agent-v2.service`).
     - Tarik **hanya folder `hub/`** dari `mochmizan/proyek-monitoring-dtedi` ke `/opt/hubbrain` (via tarball / `git sparse-checkout`), siapkan `/opt/hubbrain/venv`, user `hubadmin`, direktori `/var/lib/hubbrain`, unit `hubbrain.service`, dan `hubbrain-reload.path`.
3. **Fase 2 — Injeksi Secret & Aktivasi (`PENDING` → `APPROVED`):**
   - Operator menaruh secret ke `/etc/ztd/agent.env` (`ZTD_DEVICE_PASSWORD`, `ZTD_HUB_KEY`, `ZTD_MQTT_PASS`) + sinkronkan password user MQTT (`hubadmin`) ke `/etc/mosquitto/passwd` + pasang `cert.crt` HubGate di `/etc/ztd/hubgate-cert.crt`.
   - `ztd-agent-v2` melakukan `POST /api/v2/provisioning/register`, polling `GET /api/v2/provisioning/status`.
   - Setelah admin approve di Dashboard ZTD, `ztd-agent-v2` menarik `GET /api/v2/provisioning/manifest`, menggabungkan `hub_config` (non-secret) dengan `ZTD_HUB_KEY` & `ZTD_MQTT_PASS` dari env lokal, lalu menulis `/etc/ztd/hubbrain.env` secara atomik.
   - `hubbrain-reload.path` mendeteksi perubahan `/etc/ztd/hubbrain.env` dan otomatis me-restart `hubbrain.service`.
4. **Fase 3 — Operasional Edge Telemetry:**
   - `hubbrain.service` terhubung ke Mosquitto lokal (`127.0.0.1:1883`), melakukan sync whitelist dari Monitoring `GET /api/devices`, memfilter paket ESP, menyimpan di SQLite WAL jika jaringan Monitoring putus, dan mengirim ke Monitoring `POST /api/iot`.

---

## 3. Gap & Masalah Teknis yang Harus Diselesaikan

Berdasarkan audit kode aktual per 2026-11-25:

1. **Gap Env Contract (`agent_v2.py` vs `hub/main.py`):**
   - `render_hubbrain_env()` di `apps/agent/agent_v2.py` baru menulis 7 key (`HUB_ID`, `HUB_KEY`, `SERVER_URL`, `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASS`) dengan `SERVER_URL` berupa origin (`https://host`).
   - Padahal `hub/main.py` membutuhkan `SERVER_URL=https://<host>/api/iot`, `SERVER_DEVICES_URL=https://<host>/api/devices` (jika kosong, fallback-nya ke IP statis `192.168.72.245`), `MQTT_TOPIC`, `TLS_CERT_PATH`, dan `EDGE_CACHE_DB_PATH`.
2. **Gap Bootstrap (`apps/api/src/routes/bootstrap.py`):**
   - Belum ada instalasi `mosquitto` + `mosquitto-clients` dan hardening `/etc/mosquitto/conf.d/ztd.conf`.
   - Belum ada penarikan folder `hub/` dari `mochmizan/proyek-monitoring-dtedi`, pembuatan venv `/opt/hubbrain/venv`, user `hubadmin`, `/var/lib/hubbrain`, serta systemd unit `hubbrain.service` + `hubbrain-reload.path`.
3. **Gap TLS Hostname VPS ZTD (`nginx/certs/fullchain.pem` vs `agent_v2.py`):**
   - Sertifikat VPS ZTD hanya punya SAN `DNS:vps-zerotouchdeployment.tail8abd21.ts.net` (tanpa IP SAN `10.33.102.142`).
   - `agent_v2.py` menolak URL tanpa verifikasi TLS (`verify=True` atau `ZTD_TLS_CA_BUNDLE`). Jadi Pi wajib memakai domain `https://vps-zerotouchdeployment.tail8abd21.ts.net` (via Tailscale atau mapping `/etc/hosts` saat di LAN kampus).
4. **Gap Konfigurasi VPS `.env`:**
   - Variabel `ZTD_HUBBRAIN_HUB_ID`, `ZTD_HUBBRAIN_SERVER_URL`, `ZTD_HUBBRAIN_MQTT_HOST`, `ZTD_HUBBRAIN_MQTT_PORT` belum diset di `.env` produksi VPS sehingga `hub_config_from_env()` di `apps/api/src/provisioning/routes.py` masih mengembalikan `None`.

---

## 4. Rencana Implementasi & Traceability Tasks

### `PI-PROV-01` — Pre-Flight & Audit Target Hardware (`ztd1@10.33.79.89`)
- **Tujuan:** Memastikan kondisi OS, Python, NetworkManager, konektivitas ke VPS ZTD (`10.33.102.142`), GitHub, dan Monitoring HubGate V5 sebelum menulis perubahan ke Pi.
- **Target:** Terminal `ztd1@10.33.79.89` (read-only).
- **Verifikasi:**
  - OS Debian 64-bit (`aarch64`), `python3 >= 3.10`, `nmcli` tersedia.
  - `curl` ke `https://github.com/mochmizan/proyek-monitoring-dtedi` dan `https://vps-zerotouchdeployment.tail8abd21.ts.net/health` (via Tailscale atau `--resolve ...:443:10.33.102.142`) berhasil.
  - Konfirmasi topologi ESP node ke Pi (bind Mosquitto `127.0.0.1` vs `0.0.0.0`/AP subnet) dan alamat + `cert.crt` VPS Monitoring.
- **Status:** `[ ]` Pending

### `PI-PROV-02` — Penyelarasan Kontrak Env HubBrain V5 (`agent_v2.py` & `hubbrain_adapter.py`)
- **File Target:**
  - Modify: `apps/agent/hubbrain_adapter.py`
  - Modify: `apps/agent/agent_v2.py`
  - Modify: `apps/api/tests/test_hubbrain_adapter.py`
  - Modify: `apps/api/tests/test_agent_v2_contracts.py`
- **Perubahan:**
  - Normalisasi `server_url` origin menjadi `SERVER_URL=<origin>/api/iot`, `SERVER_DEVICES_URL=<origin>/api/devices`, `SERVER_COMMANDS_URL=<origin>/api/hub/commands`, `SERVER_UNAPPROVED_URL=<origin>/api/iot/unapproved` (aman jika caller sudah memberi `/api/iot` maupun origin polos).
  - Tambahkan field `MQTT_TOPIC=hs109rs/#`, `TLS_CERT_PATH` (default `/etc/ztd/hubgate-cert.crt`), dan `EDGE_CACHE_DB_PATH` (default `/var/lib/hubbrain/edge_cache.db`).
  - Pastikan test existing di `test_hubbrain_adapter.py` dan `test_agent_v2_contracts.py` tetap terjamin dan ditambah assertions baru.
- **Verifikasi:** `pytest apps/api/tests/test_hubbrain_adapter.py apps/api/tests/test_agent_v2_contracts.py -q`
- **Status:** `[ ]` Pending

### `PI-PROV-03` — Ekstensi `bootstrap.py`: Mosquitto Lokal + Tarik Folder `hub/` + `hubbrain.service`
- **File Target:**
  - Modify: `apps/api/src/routes/bootstrap.py`
  - Modify: `apps/api/tests/test_bootstrap_v2.py`
  - Modify: `apps/api/tests/test_bootstrap_download.py`
- **Perubahan:**
  - Tambahkan instalasi `mosquitto` + `mosquitto-clients`, pembuatan `/etc/mosquitto/conf.d/ztd.conf` (`allow_anonymous false`, `password_file /etc/mosquitto/passwd`), tanpa menulis password plaintext ke argumen CLI atau manifest.
  - Tambahkan instalasi **hanya folder `hub/`** dari `mochmizan/proyek-monitoring-dtedi` (pinned ref/commit) ke `/opt/hubbrain` menggunakan tarball stream (`curl ... | tar --strip-components=2`) atau `git sparse-checkout` (tidak clone seluruh repo `server/` / `dashboard/`).
  - Buat user `hubadmin`, direktori `/var/lib/hubbrain` (`0750 hubadmin:hubadmin`), venv `/opt/hubbrain/venv` (`pip install -r /opt/hubbrain/requirements.txt`).
  - Pasang `/etc/systemd/system/hubbrain.service` (`ProtectSystem=strict`, `ReadWritePaths=/var/lib/hubbrain`, `EnvironmentFile=/etc/ztd/hubbrain.env`) dan `/etc/systemd/system/hubbrain-reload.path` (`PathChanged=/etc/ztd/hubbrain.env`) sehingga `ztd-agent-v2` tidak memerlukan `sudo`.
- **Verifikasi:**
  - `pytest apps/api/tests/test_bootstrap_v2.py apps/api/tests/test_bootstrap_download.py apps/api/tests/test_dual_server_acceptance_16.py -q`
  - `bash -n` pada hasil output skrip `build_script()`.
- **Status:** `[ ]` Pending

### `PI-PROV-04` — Konfigurasi Manifest Server (`ZTD_HUBBRAIN_*`) & Rebuild Backend Container
- **File Target:**
  - Update config runtime: `.env` (non-secret `ZTD_HUBBRAIN_HUB_ID`, `ZTD_HUBBRAIN_SERVER_URL`, `ZTD_HUBBRAIN_MQTT_HOST=127.0.0.1`, `ZTD_HUBBRAIN_MQTT_PORT=1883`)
  - Opsional update dokumentasi env example jika ada
- **Perubahan:**
  - Rebuild image `ztd-backend` dan re-deploy via `docker-compose.prod-app.yml` setelah seluruh pytest hijau.
  - Pastikan `GET /health` dan endpoint BFF bootstrap tetap 200 OK.
- **Verifikasi:** `pytest` seluruh suite `apps/api/tests/` hijau; smoke test `POST /api/dashboard/v2/bootstrap/raspberry` mengembalikan script terbaru.
- **Status:** `[ ]` Pending

### `PI-PROV-05` — Uji Coba Provisioning End-to-End di Raspberry Pi (`ztd1@10.33.79.89`)
- **Langkah Eksekusi:**
  1. Enroll device di ZTD Dashboard (mis. `raspi-ztd1-01`) → catat `ZTD_DEVICE_PASSWORD`.
  2. Download `bootstrap-pi.sh` dari ZTD, verifikasi `head` / `bash -n`, jalankan `sudo bash bootstrap-pi.sh` di `ztd1`.
  3. Inject out-of-band secrets ke `/etc/ztd/agent.env` (`ZTD_DEVICE_PASSWORD`, `ZTD_HUB_KEY`, `ZTD_MQTT_PASS`), pasang `cert.crt` HubGate di `/etc/ztd/hubgate-cert.crt`, dan set password `hubadmin` di `/etc/mosquitto/passwd`.
  4. Pastikan `ztd1` bisa meresolve `vps-zerotouchdeployment.tail8abd21.ts.net` (Tailscale atau `/etc/hosts`) + trust TLS jika self-signed (`ZTD_TLS_CA_BUNDLE`).
  5. Approve `raspi-ztd1-01` di ZTD Dashboard.
- **Verifikasi Lulus:**
  - `systemctl is-active mosquitto ztd-agent-v2 hubbrain` → ketiganya `active`.
  - `/etc/ztd/hubbrain.env` terbuat dengan permission `0600`, berisi `SERVER_URL=.../api/iot`, `SERVER_DEVICES_URL=.../api/devices`, `EDGE_CACHE_DB_PATH=/var/lib/hubbrain/edge_cache.db`.
  - Uji `mosquitto_pub` ke `127.0.0.1:1883` topik `hs109rs/ts/data` terpantau di `journalctl -u hubbrain` (baik forward ke HubGate maupun masuk WAL `/var/lib/hubbrain/edge_cache.db`).
- **Status:** `[ ]` Pending

### `PI-PROV-06` — Audit Keamanan & Finalisasi Traceability
- **Verifikasi:**
  - Jalankan audit izin file sensitif (`/etc/ztd/agent.env`, `/etc/ztd/hubbrain.env`, `/etc/mosquitto/passwd`), cek tidak ada secret di git diff atau systemd unit/journal log.
  - Perbarui **Execution Log** di bawah dengan seluruh commit SHA dan hasil uji nyata.
- **Status:** `[ ]` Pending

---

## 5. Execution Log (Diisi Saat Eksekusi)

| Task ID | Tanggal | Commit SHA / Target | Ringkasan Perubahan & Bukti Verifikasi | Status |
|---|---|---|---|---|
| `PLAN` | 2026-11-25 | — | Dokumen plan dibuat sebagai sumber traceability. | `DONE` |
| `PI-PROV-01` | — | `ztd1@10.33.79.89` | Menunggu hasil cek pre-flight dari Pi `ztd1`. | `PENDING` |
| `PI-PROV-02` | — | — | — | `PENDING` |
| `PI-PROV-03` | — | — | — | `PENDING` |
| `PI-PROV-04` | — | — | — | `PENDING` |
| `PI-PROV-05` | — | — | — | `PENDING` |
| `PI-PROV-06` | — | — | — | `PENDING` |


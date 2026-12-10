# Zero-Touch Deployment (ZTD) — Infrastructure & Deployment

Sistem Zero-Touch Deployment (ZTD) untuk provisioning dan monitoring perangkat edge IoT (Raspberry Pi 4B dan node sensor ESP32). Perangkat cukup di-boot dari sebuah golden image, lalu otomatis menarik konfigurasi dari server provisioning melalui HTTPS — melewati discovery, klaim, enrollment, deploy modul, sampai telemetri ke sistem Monitoring — tanpa konfigurasi manual per perangkat.

Proyek Penelitian Terpadu (PMLD), Kelompok Zero-Touch Deployment Unit IoT, Departemen Teknik Elektro dan Informatika, Sekolah Vokasi, Universitas Gadjah Mada, Semester Gasal 2026. Expo dilaksanakan 3 Desember 2026 (11:00–15:00 WIB) dan proyek dinyatakan selesai 10 Desember 2026.

## Arsitektur

Komponen utama yang saling terhubung:

1. **Golden image** — Raspberry Pi OS 64-bit (`ztd-golden-arm64.img`) dengan USB boot, layanan first-boot systemd, NetworkManager, dan profil Wi-Fi staging WPA2.
2. **Bootstrap HTTPS Pull** — discovery, autentikasi token, validasi identitas perangkat, pengambilan konfigurasi dari server pusat, dan migrasi dari jaringan staging ke jaringan produksi.
3. **Backend FastAPI** — discovery claim dan enrollment, endpoint profil (`PUT /profiles/{id}`), validasi eksekusi perangkat fisik (`real_device_verified`), dan integrasi HubBrain; basis data PostgreSQL 16.
4. **MQTT** — broker Eclipse Mosquitto untuk komunikasi perangkat edge dan telemetri.
5. **Dashboard Pusat Provisioning (5 tahap)** — alur terpandu untuk operator lapangan: penyiapan perangkat/discovery, klaim dan penetapan profil, konfigurasi jaringan, deploy modul, dan pemantauan status perangkat.
6. **Monitoring (HubBrain)** — pairing hub, telemetri, dan approval node sensor ESP32.

## Isi repo

- `apps/api/` — backend FastAPI (provisioning, discovery claim, enrollment, deployment modul).
- `apps/agent/` — runtime agent perangkat: first-boot, HTTPS Pull bootstrap, eksekusi modul, dan HubBrain runtime.
- `ZTD-Firza-Kit/` — toolkit operator untuk menyiapkan image (lihat di bawah).
- `nginx/` — reverse proxy dan routing API (termasuk lokasi `/api/agent/v2/`).
- `mosquitto/` — konfigurasi broker MQTT dan ACL.
- `docker-compose.yml`, `docker-compose.prod-app.yml` — stack produksi (PostgreSQL, Mosquitto, API, Nginx).
- `scripts/` — health-check, deploy, backup/restore database, dan timer systemd.
- `dashboard/` — laporan misi dashboard (source UI dashboard ada di branch `sprint6/mvp-slice1-bootstrap`).

## ZTD Firza Kit — toolkit operator

Toolkit untuk menyiapkan image Raspberry Pi 4B sebelum uji lapangan (Windows + WSL2):

- `1-Setup-WSL-Firza.bat` / `1-setup-wsl-firza.ps1` — setup WSL (Ubuntu 24.04) sekali pakai.
- `2-Inject-Pi.bat` / `2-inject-and-prepare.ps1` — injeksi identitas perangkat, trust anchor TLS (Root CA), dan profil Wi-Fi staging WPA2 ke partisi citra.
- `golden_image_toolkit.py` — toolkit injeksi dengan validasi checksum SHA-256 dan pemeriksaan konfigurasi systemd.
- `auth-template.json` — template otorisasi perangkat (harus diisi).
- `pull-ca.pem` — Root CA publik yang disertakan.
- `ztd-golden-arm64.img.sha256` — sidecar SHA-256 image generik.

File image `ztd-golden-arm64.img` (~3 GB) tidak disimpan di Git. Image tersedia di laptop tim dan Google Drive: https://drive.google.com/drive/folders/14uc8lSUMtgy3p3kz-bStheMDHLaJl68p — verifikasi SHA-256 sebelum flashing.

Panduan lengkap: `ZTD-Firza-Kit/README-FIRZA.md`.

## Menjalankan (produksi)

```bash
docker compose -f docker-compose.prod-app.yml up -d
```

Layanan: backend FastAPI, PostgreSQL 16, Mosquitto, dan Nginx sebagai reverse proxy.

URL layanan (jaringan kampus UGM): provisioning https://10.33.102.142, Monitoring https://10.33.102.141.

## Status dan verifikasi

- Expo 3 Desember 2026 berjalan lancar dengan demo perangkat `raspi-ztd3` (SN `10000000b70b481b`) dan node ESP32.
- Satu-satunya modul executable yang didukung untuk deployment adalah `edge-host-observer`; status deployment diverifikasi dari bukti eksekusi di perangkat fisik (`real_device_verified`).
- Seluruh klaim keadaan perangkat dalam laporan merujuk pada jendela verifikasi 2–3 Desember 2026.

## Tim

- Danu — Project Manager + IoT Engineer
- David Candra Wicaksono — Full-Stack Engineer
- Luqman — Infra Engineer
- Devin — Backend Engineer
- Fatah — Frontend Engineer
- Firza — IoT Engineer

Dosen pembimbing: Ir. Nur Rohman Rosyid, S.T., M.T., D.Eng., IPM.

## Repo terkait

- Monitoring (HubBrain): https://github.com/mochmizan/proyek-monitoring-dtedi

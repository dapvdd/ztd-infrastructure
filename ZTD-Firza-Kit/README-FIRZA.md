# ZTD Field Kit — Panduan Operator (Firza)

Status: **`LOCAL_PREPARATION_ONLY`**. Kit ini menyiapkan image Raspberry Pi 4 B
untuk uji lapangan. Kit ini **bukan** otorisasi produksi, bukan akses remote,
dan tidak melakukan deploy ke server mana pun.

> `ztd-golden-arm64.img` tidak disimpan di Git karena ukurannya ~3 GB. Operator
> harus menyediakan file image secara lokal, lalu verifikasi SHA-256 sebelum
> menjalankan langkah 2.

## Isi folder

| File | Fungsi |
|---|---|
| `1-Setup-WSL-Firza.bat` | Launcher setup WSL sekali pakai (klik dua kali). |
| `1-setup-wsl-firza.ps1` | Isi setup: cek/pasang `Ubuntu-24.04`, pasang `python3`, `parted`, `e2fsprogs`, `util-linux` sebagai root WSL. |
| `2-Inject-Pi.bat` | Launcher injeksi perangkat (klik dua kali). |
| `2-inject-and-prepare.ps1` | Cek UGM, validasi input, salin image, jalankan `mount-rw` -> `inject-device` -> `unmount`. |
| `auth-template.json` | Template 3 kunci. **Harus diisi**, jangan dipakai apa adanya. |
| `pull-ca.pem` | **Root CA publik sudah disertakan** (`CN = ZTD Native UGM Root CA, O = ZTD`). Tidak perlu diambil lagi; jangan diganti dengan sertifikat server/leaf. |
| `golden_image_toolkit.py` | Toolkit injeksi yang menerima profil staging WPA2 `ztdraspi` saat validasi image. |
| `ztd-golden-arm64.img` | Image generik dengan profil staging WPA2 `ztdraspi` sudah tertanam. **Jangan pernah ditulis/di-flash langsung.** |
| `ztd-golden-arm64.img.sha256` | Sidecar SHA-256 image generik. |

Profil jaringan di dalam image:

- `/etc/ztd/staging-network.json` — `ssid=ztdraspi`, `interface=wlan0`,
  `auth.type=wpa-psk`, `auth.psk=ztdraspi`, `revision=generic-wpa2-staging-v1`.
- `/etc/NetworkManager/system-connections/ztdraspi.nmconnection` —
  `root:root` mode `600`, `key-mgmt=wpa-psk`, `psk=ztdraspi`,
  `autoconnect=true`, `autoconnect-priority=100`.
- `/etc/wpa_supplicant/wpa_supplicant.conf` — `country=ID` untuk memastikan
  WiFi tidak terblokir/regdomain saat boot headless.

`firstboot.py` membaca `staging-network.json` lewat `validate_network()` dan
menulis profil sementara berprioritas rendah di
`/var/lib/ztd-bootstrap/staging-profile/`; profil `/etc/NetworkManager` di atas
**tidak ditimpa** dan tetap menjadi koneksi autoconnect utama saat boot.

SHA-256 image generik (diverifikasi setelah penanaman profil WPA2 + WiFi country `ID`):

    8b5b7c72e8ca307a5e02edd00ab57c23f104d9b5df241b0176dfd597f3c33800  ztd-golden-arm64.img

## Langkah 1 — Setup WSL (sekali saja)

1. Klik kanan `1-Setup-WSL-Firza.bat` -> **Run as administrator** (script akan meminta elevate otomatis jika belum admin).
2. Tunggu sampai muncul `SETUP_WSL_OK=1`.
3. Jika Windows meminta reboot, reboot lalu jalankan sekali lagi.
4. Jika gagal dengan pesan `python3 belum tersedia`, ulangi langkah ini.

## Langkah 2 — Jaringan & Hotspot Staging WPA2 (`ztdraspi`)

1. Sambung laptop ke **Wi-Fi UGM**. Script langkah 5 akan mengecek TCP `443` ke `10.33.102.142`.
2. Nyalakan **Mobile Hotspot Windows** di laptop dengan pengaturan:
   - **Share my Internet connection from:** Wi-Fi UGM
   - **Network name (SSID):** `ztdraspi` (huruf kecil semua)
   - **Network password:** `ztdraspi` (huruf kecil semua)
   - **Security:** `WPA2-Personal` / `WPA2-PSK` (**jangan** open/unsecured)
   - **Network band:** `2.4 GHz` (paling stabil untuk first-boot Pi)
3. Pastikan DHCP hotspot aktif dan laptop tetap terhubung ke UGM selama Pi melakukan discovery.

## Langkah 3 — Ambil autorisasi satu perangkat

Dari dashboard/issuer di `https://10.33.102.142`, minta/generate untuk **satu** Raspberry Pi 4 B:

- `device_id` berformat `raspi-<huruf-kecil/angka>`, mis. `raspi-a1b2c3`.
- Serial hardware Pi 4 B (16 digit hex; pakai yang terbaca di label/CPUInfo).
- `discovery_token` **satu pakai**, panjang 32–256 karakter ASCII.

**Sertifikat Root CA sudah tersedia di folder kit ini sebagai `pull-ca.pem`** — sudah diverifikasi dengan `openssl` (subject = issuer = `CN = ZTD Native UGM Root CA, O = ZTD`, `CA:TRUE`, tanpa private key) dan sudah berhasil memverifikasi sertifikat server yang dilayani `10.33.102.142:443`. **Tidak perlu mengambil atau menyalin CA lagi.** Jangan menggantinya dengan `fullchain.pem`/`server.crt` (sertifikat server/leaf), karena itu bukan Root CA.

Jangan pernah memasukkan private key, password, atau token orang lain. Token hanya berlaku sekali dan akan dihapus Pi setelah exchange berhasil.

## Langkah 4 — Isi `auth.json`

1. Salin `auth-template.json` menjadi `auth.json` di folder kit ini.
2. Isi ketiga kunci saja — **tepat** `device_id`, `origin`, `discovery_token`:

    {
      "device_id": "raspi-a1b2c3",
      "origin": "https://10.33.102.142",
      "discovery_token": "<token satu pakai dari issuer>"
    }

3. Placeholder seperti `raspi-XXXXXXXX`, `REPLACE_...`, `<...>` ditolak.
4. **Biarkan `pull-ca.pem` apa adanya.** File Root CA publik ini sudah **pre-bundled** di folder kit; cukup tekan Enter saat script meminta path CA (default-nya `pull-ca.pem`). Jangan menimpa atau menggantinya dengan sertifikat lain.
5. Jangan simpan `auth.json` di Git, jangan kirim lewat chat/email.

## Langkah 5 — Injeksi image per-device

1. Klik dua kali `2-Inject-Pi.bat`.
2. Isi prompt: path `auth.json`, path CA PEM (**tekan Enter untuk memakai `pull-ca.pem` yang sudah pre-bundled**), serial Pi; nama image output boleh kosong (default `ztd-pi4b-ready.img`).
3. Script akan:
   - mengecek `10.33.102.142:443`;
   - memvalidasi JSON, 3 kunci, format `device_id`, token, CA publik, serial;
   - menyalin `ztd-golden-arm64.img` -> `ztd-pi4b-ready.img` lalu memverifikasi SHA-256 salinan;
   - menjalankan `mount-rw`, `inject-device` (file auth disalin ke `/root` dengan mode `600`, CA mode `644`), lalu `unmount`;
   - menghapus file auth sementara di WSL melalui `trap cleanup EXIT`, termasuk saat script gagal.
4. Tanda sukses: `AUTH_VALID=1`, `CA_VALID=1`, `OUTPUT_SHA256_OK=...`, `INJECTION_COMPLETE=1`, lalu `READY_IMAGE=...`.
5. Image generik tetap utuh; hanya `READY_IMAGE` yang berisi binding perangkat. Profil WPA2 `ztdraspi` sudah melekat di kedua image.

## Langkah 6 — Flash ke USB Flash Drive 64 GB (HATI-HATI)

Gunakan Raspberry Pi Imager atau balenaEtcher:

1. Pasang **USB Flash Drive 64 GB** dan **catat nama/huruf drive-nya**.
2. Pilih `ztd-pi4b-ready.img` (bukan `ztd-golden-arm64.img`).
3. Pilih target **USB Flash Drive 64 GB** yang benar. **Semua data di target akan dihapus.**
4. Periksa lagi kapasitas (~64 GB) dan huruf drive sebelum klik Write. Jangan pernah memilih disk sistem Windows atau drive kerja lain.
5. Setelah selesai, keluarkan USB drive dengan aman.

## Langkah 7 — Boot Pi 4 B headless dan claim

1. Pastikan slot microSD Pi kosong, colokkan **USB Flash Drive 64 GB** ke port USB Raspberry Pi 4 B, lalu nyalakan daya Pi.
2. Pastikan hotspot `ztdraspi` di laptop aktif dengan **WPA2-Personal dan password `ztdraspi`**. Pi akan otomatis terhubung (`autoconnect=true`, prioritas `100`) dan mendaftarkan diri ke `https://10.33.102.142`.
3. Cek koneksi Pi dari laptop: `nmcli -g GENERAL.STATE,GENERAL.CON-UUID device show wlan0` di Pi harus menunjukkan `100 (connected)` dan UUID `6f1b0d4c-3a2e-4b7f-9c5d-8e2a1b6f0d43`.
4. Buka dashboard ZTD di browser laptop (`https://10.33.102.142`), lalu lakukan **claim/authorization** memakai `device_id` dan serial yang sama seperti langkah 3–5, sekaligus isi profil Wi-Fi UGM untuk tahap migrasi jaringan.
5. Jika claim gagal karena token sudah terpakai, minta token baru untuk `device_id` yang sama dan ulangi langkah 4–6 dengan image output baru.

## Kode kegagalan umum

| Pesan | Arti / tindakan |
|---|---|
| `UGM_TCP443_UNREACHABLE` | Sambung Wi-Fi UGM, lalu ulangi. |
| `WSL_*` / `python3 belum tersedia` | Ulangi `1-Setup-WSL-Firza.bat`, reboot bila diminta. |
| `AUTH_INVALID_KEYS` / `AUTH_INVALID_*` | Perbaiki `auth.json` sesuai template. |
| `CA_MISSING` / `CA_INVALID` | Pakai `pull-ca.pem` yang sudah pre-bundled (tekan Enter saat diminta); jangan pakai `fullchain.pem`/`server.crt`. |
| `SERIAL_INVALID` | Serial harus 4–64 karakter `[A-Za-z0-9_-]`. |
| `OUTPUT_EXISTS` / `OUTPUT_SHA_MISMATCH` | Ganti nama output atau hapus salinan rusak, lalu ulangi. |
| `INJECTION_FAILED` | Baca output toolkit; mount dilepas otomatis. Image generik aman. |
| Pi tidak joining `ztdraspi` | hotspot harus WPA2-Personal dengan SSID `ztdraspi` dan password `ztdraspi` (bukan open); band `2.4 GHz`, DHCP aktif. |
| `Staging profile must be ztdraspi (open or kit WPA2 PSK)` | `staging-network.json` di image berubah. Kembalikan `auth.type=wpa-psk`, `auth.psk=ztdraspi`. |
| `Invalid PSK` / `VALIDATE_NETWORK` gagal | PSK harus 8–63 karakter; teks `ztdraspi` sudah sesuai, jangan diubah. |

## Batasan

- Tidak ada koneksi ke Pi, USB, hotspot, ataupun server produksi yang dibuat oleh kit ini.
- Verifikasi produksi (flash nyata, boot fisik, join WPA2, claim berhasil, telemetri) tetap harus dicatat terpisah oleh operator.

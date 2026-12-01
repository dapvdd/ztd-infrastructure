#requires -Version 5.1
[CmdletBinding()]
param(
    [string]$KitDir = $PSScriptRoot,
    [string]$Distro = 'Ubuntu-24.04',
    [string]$AuthFile,
    [string]$CaFile,
    [string]$Serial,
    [string]$OutputImage = 'ztd-pi4b-ready.img'
)

$ErrorActionPreference = 'Stop'

$ExpectedImageSha = '8B5B7C72E8CA307A5E02EDD00AB57C23F104D9B5DF241B0176DFD597F3C33800'
$IssuerHost = '10.33.102.142'
$ExpectedOrigin = 'https://10.33.102.142'
$GoldenName = 'ztd-golden-arm64.img'
$ToolkitName = 'golden_image_toolkit.py'

function Write-Step {
    param([string]$Message)
    Write-Host "`n== $Message" -ForegroundColor Cyan
}

function Convert-ToWslPath {
    param([string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($root -notmatch '^[A-Za-z]:\\$') {
        throw "Path harus berupa drive Windows lokal: $Path"
    }
    $letter = $root.Substring(0, 1).ToLowerInvariant()
    $relative = $full.Substring($root.Length).Replace('\', '/')
    return "/mnt/$letter$relative"
}

function Convert-ToShellLiteral {
    param([string]$Value)
    return "'" + $Value.Replace("'", "'\''") + "'"
}

function Test-Placeholder {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return $true }
    $markers = @('CHANGE', 'REPLACE', 'PLACEHOLDER', 'YOUR_', '<', '>', 'XXXX', 'TODO', 'SAMPLE', 'EXAMPLE', 'DUMMY', 'ISI_')
    foreach ($marker in $markers) {
        if ($Value.IndexOf($marker, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { return $true }
    }
    return $false
}

function Test-IssuerReachable {
    param([string]$HostName, [int]$Port, [int]$TimeoutMs = 5000)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($HostName, $Port)
        if (-not $task.Wait($TimeoutMs)) { return $false }
        return ($task.Status -eq [System.Threading.Tasks.TaskStatus]::RanToCompletion)
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

Write-Step 'Memeriksa WSL dan toolkit'
$kitFull = [System.IO.Path]::GetFullPath($KitDir)
if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
    throw 'wsl.exe tidak ditemukan. Jalankan 1-Setup-WSL-Firza.bat lebih dulu.'
}
$listed = & wsl.exe --list --quiet 2>&1
$names = @($listed | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_.Length -gt 0 })
if (@($names | Where-Object { $_ -ieq $Distro }).Count -eq 0) {
    throw "Distro $Distro belum ada. Jalankan 1-Setup-WSL-Firza.bat lebih dulu."
}
& wsl.exe --distribution $Distro --user root -- python3 --version 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "python3 belum tersedia di WSL root. Jalankan 1-Setup-WSL-Firza.bat lebih dulu."
}
foreach ($required in @($GoldenName, $ToolkitName)) {
    if (-not (Test-Path -LiteralPath (Join-Path $kitFull $required) -PathType Leaf)) {
        throw "File kit hilang: $required"
    }
}

Write-Step "Mengecek jaringan UGM ke $IssuerHost`:443"
if (-not (Test-IssuerReachable -HostName $IssuerHost -Port 443)) {
    throw "UGM_TCP443_UNREACHABLE: $IssuerHost:443 tidak dapat dijangkau dalam 5 detik. Sambung Wi-Fi UGM lalu ulangi."
}
Write-Host 'UGM_TCP443_OK=1' -ForegroundColor Green

$defaultAuth = Join-Path $kitFull 'auth.json'
if ([string]::IsNullOrWhiteSpace($AuthFile)) {
    $answer = Read-Host "Path auth.json (Enter = $defaultAuth)"
    $AuthFile = if ([string]::IsNullOrWhiteSpace($answer)) { $defaultAuth } else { $answer.Trim() }
}
$defaultCa = Join-Path $kitFull 'pull-ca.pem'
if ([string]::IsNullOrWhiteSpace($CaFile)) {
    $answer = Read-Host "Path CA certificate PEM (Enter = $defaultCa)"
    $CaFile = if ([string]::IsNullOrWhiteSpace($answer)) { $defaultCa } else { $answer.Trim() }
}
if ([string]::IsNullOrWhiteSpace($Serial)) {
    $Serial = Read-Host 'Serial hardware Raspberry Pi 4 B (tanpa spasi)'
}

Write-Step 'Memvalidasi auth.json (token tidak akan ditampilkan)'
if (-not (Test-Path -LiteralPath $AuthFile -PathType Leaf)) {
    throw "AUTH_MISSING: $AuthFile"
}
try {
    $auth = [System.IO.File]::ReadAllText($AuthFile) | ConvertFrom-Json -ErrorAction Stop
} catch {
    throw "AUTH_INVALID_JSON: $($_.Exception.Message)"
}
if ($auth -isnot [pscustomobject]) {
    throw 'AUTH_INVALID_JSON: root harus berupa objek JSON.'
}
$keys = @($auth.PSObject.Properties.Name | Sort-Object)
if (($keys -join ',') -ne 'device_id,discovery_token,origin') {
    throw 'AUTH_INVALID_KEYS: auth.json harus tepat device_id, origin, discovery_token.'
}
foreach ($key in @('device_id', 'origin', 'discovery_token')) {
    if ($auth.$key -isnot [string]) {
        throw "AUTH_INVALID_TYPE: $key harus string."
    }
}
$deviceId = [string]$auth.device_id
$origin = [string]$auth.origin
if ($deviceId -notmatch '^raspi-[a-z0-9-]{3,20}$' -or (Test-Placeholder $deviceId)) {
    throw 'AUTH_INVALID_DEVICE_ID: gunakan raspi-<huruf-kecil/angka> sesuai issuer.'
}
if (Test-Placeholder $origin) {
    throw 'AUTH_INVALID_ORIGIN: origin masih placeholder.'
}
$originUri = $null
if (-not [System.Uri]::TryCreate($origin, [System.UriKind]::Absolute, [ref]$originUri) -or $originUri.Scheme -ne 'https') {
    throw 'AUTH_INVALID_ORIGIN: origin harus URL https.'
}
if ($origin -ne $ExpectedOrigin) {
    throw "AUTH_INVALID_ORIGIN: origin harus $ExpectedOrigin."
}
$token = [string]$auth.discovery_token
if ($token -notmatch '^[!-~]{32,256}$' -or (Test-Placeholder $token)) {
    throw 'AUTH_INVALID_TOKEN: discovery_token bukan token satu pakai yang valid (32-256 karakter ASCII).'
}
Write-Host 'AUTH_VALID=1' -ForegroundColor Green

Write-Step 'Memvalidasi CA certificate (public PEM saja)'
if (-not (Test-Path -LiteralPath $CaFile -PathType Leaf)) {
    throw "CA_MISSING: $CaFile"
}
$caBytes = [System.IO.File]::ReadAllBytes($CaFile)
$caText = [System.Text.Encoding]::ASCII.GetString($caBytes)
if (-not $caText.Contains('BEGIN CERTIFICATE')) {
    throw 'CA_INVALID: tidak ada BEGIN CERTIFICATE.'
}
if ($caText.Contains('PRIVATE KEY')) {
    throw 'CA_INVALID: private key dilarang; hanya sertifikat publik.'
}
Write-Host 'CA_VALID=1' -ForegroundColor Green

Write-Step 'Memvalidasi serial hardware'
$serialValue = ([string]$Serial).Trim()
if ($serialValue -notmatch '^[A-Za-z0-9_-]{4,64}$' -or (Test-Placeholder $serialValue)) {
    throw 'SERIAL_INVALID: gunakan 4-64 karakter [A-Za-z0-9_-], sesuai serial Pi.'
}

Write-Step 'Memeriksa nama image output'
if ([string]::IsNullOrWhiteSpace($OutputImage)) { $OutputImage = 'ztd-pi4b-ready.img' }
$OutputImage = $OutputImage.Trim()
if ($OutputImage -notmatch '^[A-Za-z0-9._-]+$' -or $OutputImage -match '\.\.' -or $OutputImage -eq $GoldenName) {
    throw 'OUTPUT_INVALID: nama image output tidak aman atau sama dengan image generik.'
}
$dest = Join-Path $kitFull $OutputImage
if (Test-Path -LiteralPath $dest) {
    throw "OUTPUT_EXISTS: $dest sudah ada. Hapus atau ganti nama sebelum mengulang."
}

Write-Step 'Menyalin image generik ke image per-device'
Copy-Item -LiteralPath (Join-Path $kitFull $GoldenName) -Destination $dest -ErrorAction Stop
$destSha = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToUpperInvariant()
if ($destSha -ne $ExpectedImageSha) {
    throw "OUTPUT_SHA_MISMATCH: $destSha"
}
Write-Host "OUTPUT_SHA256_OK=$destSha" -ForegroundColor Green

Write-Step 'Menulis runner WSL dengan trap cleanup'
$wslKit = Convert-ToWslPath $kitFull
$wslAuth = Convert-ToWslPath (Resolve-Path -LiteralPath $AuthFile).ProviderPath
$wslCa = Convert-ToWslPath (Resolve-Path -LiteralPath $CaFile).ProviderPath
$wslTool = Convert-ToWslPath (Join-Path $kitFull $ToolkitName)
$wslImage = Convert-ToWslPath $dest

$bashScript = @'
#!/usr/bin/env bash
set -euo pipefail

KIT=__KIT__
TOOL="$KIT/golden_image_toolkit.py"
IMAGE=__IMAGE__
AUTH_SRC=__AUTH__
CA_SRC=__CA__
SERIAL=__SERIAL__
ORIGIN=__ORIGIN__

PY=$(command -v python3)
test -n "$PY" || { echo "PYTHON3_MISSING=1" >&2; exit 2; }

MNT=$(mktemp -d /root/ztd-mnt.XXXXXX)
AUTH=$(mktemp /root/ztd-auth.XXXXXX)
CA=$(mktemp /root/ztd-ca.XXXXXX)

cleanup() {
  if mountpoint -q "$MNT" 2>/dev/null; then
    umount "$MNT" || true
  fi
  rm -f "$AUTH" "$CA"
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

chmod 600 "$AUTH"
cp "$AUTH_SRC" "$AUTH"
chmod 644 "$CA"
cp "$CA_SRC" "$CA"

echo "IMAGE=$IMAGE"
echo "SERIAL=$SERIAL"
echo "ORIGIN=$ORIGIN"

"$PY" "$TOOL" mount-rw --image "$IMAGE" --mountpoint "$MNT"
"$PY" "$TOOL" inject-device --root "$MNT" \
  --authorization "$AUTH" \
  --expected-serial "$SERIAL" \
  --origin "$ORIGIN" \
  --ca-file "$CA"
"$PY" "$TOOL" unmount --mountpoint "$MNT"

echo "INJECTION_COMPLETE=1"
'@
$bashScript = $bashScript.Replace('__KIT__', (Convert-ToShellLiteral $wslKit))
$bashScript = $bashScript.Replace('__IMAGE__', (Convert-ToShellLiteral $wslImage))
$bashScript = $bashScript.Replace('__AUTH__', (Convert-ToShellLiteral $wslAuth))
$bashScript = $bashScript.Replace('__CA__', (Convert-ToShellLiteral $wslCa))
$bashScript = $bashScript.Replace('__SERIAL__', (Convert-ToShellLiteral $serialValue))
$bashScript = $bashScript.Replace('__ORIGIN__', (Convert-ToShellLiteral $origin))
$bashScript = $bashScript.Replace("`r`n", "`n")

$runnerPath = Join-Path $kitFull '.ztd-inject-runner.sh'
[System.IO.File]::WriteAllText($runnerPath, $bashScript, [System.Text.UTF8Encoding]::new($false))
try {
    $wslRunner = Convert-ToWslPath $runnerPath
    Write-Step 'Menjalankan mount-rw + inject-device + unmount di WSL root'
    $runnerOutput = & wsl.exe --distribution $Distro --user root -- bash "$wslRunner" 2>&1
    $runnerRc = $LASTEXITCODE
    $runnerOutput | ForEach-Object { Write-Host $_ }
} finally {
    Remove-Item -LiteralPath $runnerPath -Force -ErrorAction SilentlyContinue
}
if ($runnerRc -ne 0 -or -not ($runnerOutput -match 'INJECTION_COMPLETE=1')) {
    throw "INJECTION_FAILED: toolkit keluar dengan RC=$runnerRc. Image generik tidak diubah."
}

Write-Host "`nREADY_IMAGE=$dest" -ForegroundColor Green
Write-Host "READY_IMAGE_SHA256=$destSha" -ForegroundColor Green
Write-Host "DEVICE_ID=$deviceId" -ForegroundColor Green
Write-Host "SERIAL=$serialValue" -ForegroundColor Green
Write-Host 'Langkah berikut: flash image READY ke USB Flash Drive 64 GB, boot Pi 4 B headless. Pi otomatis bergabung ke hotspot WPA2 ztdraspi (SSID=ztdraspi, password=ztdraspi), lalu claim lewat dashboard.'

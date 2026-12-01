#requires -Version 5.1
[CmdletBinding()]
param([switch]$Elevated)

$ErrorActionPreference = 'Stop'
$Distro = 'Ubuntu-24.04'
$Packages = @('python3', 'parted', 'e2fsprogs', 'util-linux')

function Write-Step {
    param([string]$Message)
    Write-Host "`n== $Message" -ForegroundColor Cyan
}

if (-not $Elevated) {
    $principal = New-Object Security.Principal.WindowsPrincipal -ArgumentList (
        [Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Host 'Setup WSL harus dijalankan sebagai Administrator. Membuka jendela elevate...' -ForegroundColor Yellow
        $elevateArgs = @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
            ('"' + $PSCommandPath + '"'), '-Elevated'
        )
        Start-Process -FilePath 'powershell.exe' -ArgumentList $elevateArgs -Verb RunAs | Out-Null
        exit 0
    }
}

Write-Step 'Memeriksa wsl.exe'
$wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
if ($null -eq $wsl) {
    throw 'wsl.exe tidak ditemukan. Aktifkan Windows Subsystem for Linux lebih dulu.'
}

Write-Step "Memeriksa distro WSL $Distro"
$listed = & wsl.exe --list --quiet 2>&1
$names = @($listed | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_.Length -gt 0 })
$present = @($names | Where-Object { $_ -ieq $Distro }).Count -gt 0
if (-not $present) {
    Write-Host "Distro $Distro belum terpasang. Menginstall..."
    & wsl.exe --install --distribution $Distro
    if ($LASTEXITCODE -ne 0) {
        throw "wsl --install gagal (RC=$LASTEXITCODE)."
    }
    Write-Host 'Jika Windows meminta reboot, lakukan reboot lalu jalankan script ini sekali lagi.' -ForegroundColor Yellow
}

Write-Step "Menyiapkan root WSL $Distro"
& wsl.exe --distribution $Distro --user root -- true 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Distro $Distro belum siap. Reboot Windows lalu jalankan script ini lagi."
}

Write-Step 'Menginstall python3, parted, e2fsprogs, util-linux'
$aptCmd = 'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y ' + ($Packages -join ' ')
& wsl.exe --distribution $Distro --user root -- bash -lc $aptCmd
if ($LASTEXITCODE -ne 0) {
    throw "Instalasi paket gagal (RC=$LASTEXITCODE). Periksa koneksi internet lalu ulangi."
}

Write-Step 'Verifikasi paket'
& wsl.exe --distribution $Distro --user root -- bash -lc 'python3 --version; command -v parted; command -v e2fsck; command -v losetup'
if ($LASTEXITCODE -ne 0) {
    throw 'Verifikasi paket gagal.'
}

Write-Host "`nSETUP_WSL_OK=1" -ForegroundColor Green
Write-Host 'Berikutnya: sambung Wi-Fi UGM, siapkan auth.json dan CA PEM, lalu jalankan 2-Inject-Pi.bat.'

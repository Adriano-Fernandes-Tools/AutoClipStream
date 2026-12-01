param(
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Version = python -c "import sys; sys.path.insert(0, 'scripts'); import version; print(version.APP_VERSION)"
$Version = $Version.Trim()
Write-Host "Building AutoClipStream v$Version..." -ForegroundColor Cyan

Write-Host "Checking faster-whisper / PyAV decode compatibility..." -ForegroundColor Cyan
@'
import io, wave
import sys
sys.path.insert(0, "scripts")
from hardware_profile import _ensure_pyav_open_compat
_ensure_pyav_open_compat()
import av, faster_whisper.audio as fa
buf = io.BytesIO()
with wave.open(buf, "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(b"\x00\x00" * 1600)
buf.seek(0)
arr = fa.decode_audio(buf, sampling_rate=16000)
assert len(arr) == 1600, f"Unexpected decoded length: {len(arr)}"
print(f"  OK decode_audio (av={av.__version__})")
'@ | python -
if ($LASTEXITCODE -ne 0) { throw "faster-whisper / PyAV compatibility check failed." }

if (Test-Path "dist\AutoClipStream") { Remove-Item -Recurse -Force "dist\AutoClipStream" }
if (Test-Path "build") { Remove-Item -Recurse -Force "build" }

pyinstaller --clean --noconfirm AutoClipStream.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

$ExePath = Join-Path $Root "dist\AutoClipStream\AutoClipStream.exe"
if (-not (Test-Path $ExePath)) { throw "Executable not found at $ExePath" }

Write-Host "Running frozen executable smoke tests..." -ForegroundColor Cyan
$env:ACS_TEST_EXE = $ExePath
@'
import os, subprocess, sys
exe = os.environ["ACS_TEST_EXE"]
checks = [
    ["--module", "streamlink", "--version"],
    ["--module", "yt_dlp", "--version"],
    ["--worker", "auto_clip", "--help"],
    ["--worker", "preparar_lote", "--help"],
    ["--worker", "finalizar_lote", "--help"],
    ["--worker", "cortar_marcadores", "--help"],
    ["--worker", "editar_vertical", "--help"],
    ["--worker", "gravar_lives", "--help"],
]
for args in checks:
    r = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("FAILED:", args, r.stderr, file=sys.stderr)
        sys.exit(1)
    first_line = (r.stdout.strip().splitlines() or ["ok"])[0]
    print(f"  OK {args[1]}: {first_line[:80]}")
'@ | python -
if ($LASTEXITCODE -ne 0) { throw "Frozen smoke test failed." }

if (-not $SkipInstaller) {
    $IsccCandidates = @(
        (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    ) | Where-Object { $_ -and (Test-Path $_) }

    $Iscc = $IsccCandidates | Select-Object -First 1
    if (-not $Iscc) {
        throw "Inno Setup (ISCC.exe) not found. Install via: winget install JRSoftware.InnoSetup"
    }

    Write-Host "Compiling Windows installer with ISCC..." -ForegroundColor Cyan
    & $Iscc "/DMyAppVersion=$Version" "installer\AutoClipStream.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed." }
    Write-Host "Installer created: $Root\dist\AutoClipStream-Setup.exe" -ForegroundColor Green
}

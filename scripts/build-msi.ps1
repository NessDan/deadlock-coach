[CmdletBinding()]
param(
    [Parameter()]
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$Version = "1.0.2",

    [Parameter()]
    [switch]$RebuildExe,

    [Parameter()]
    [switch]$SkipSelfTest
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$BuildDir = Join-Path $RepoRoot "build"
$ReleaseDir = Join-Path $BuildDir "Release"
$AppDir = Join-Path $ReleaseDir "DeadlockCoach"
$DistDir = Join-Path $RepoRoot "dist"
$VenvDir = Join-Path $RepoRoot ".venv-build"

$ExePath = Join-Path $AppDir "DeadlockCoach.exe"
$CaDllPath = Join-Path $ReleaseDir "deadlock_coach_msi_ca.dll"
$BuilderPath = Join-Path $ReleaseDir "deadlock_make_msi.exe"
$LicensePath = Join-Path $RepoRoot "LICENSE"
$ReadmePath = Join-Path $RepoRoot "README.md"
$IconPath = Join-Path $RepoRoot "resources\deadlock_coach.ico"
$MsiPath = Join-Path $DistDir "DeadlockCoach-$Version-win-x64.msi"

New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
New-Item -ItemType Directory -Path $DistDir -Force | Out-Null

# 1. Generate multi-size Windows .ico if missing
if (-not (Test-Path -LiteralPath $IconPath)) {
    Write-Host "[1/4] Generating multi-size Deadlock Coach .ico..."
    Push-Location $RepoRoot
    try {
        & py -3 -c "from pathlib import Path; from deadlock.desktop_app import write_app_ico; write_app_ico(Path(r'$IconPath'))"
        if ($LASTEXITCODE -ne 0) { throw "Failed generating $IconPath" }
    } finally {
        Pop-Location
    }
}

# 2. Freeze standalone --onedir DeadlockCoach app via isolated .venv-build PyInstaller
#    (--onedir eliminates the duplicate parent unpacker process & %TEMP% extraction for instant boot & ultra-low tray RAM)
if ($RebuildExe -or (-not (Test-Path -LiteralPath $ExePath))) {
    Write-Host "[2/4] Freezing --onedir DeadlockCoach app with PyInstaller..."
    $VenvPy = Join-Path $VenvDir "Scripts\python.exe"
    $PyiExe = Join-Path $VenvDir "Scripts\pyinstaller.exe"
    if (-not (Test-Path -LiteralPath $VenvPy)) {
        & py -3 -m venv --system-site-packages $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "Failed creating build venv at $VenvDir" }
    }
    if (-not (Test-Path -LiteralPath $PyiExe)) {
        & $VenvPy -m pip install --disable-pip-version-check --quiet pyinstaller
        if ($LASTEXITCODE -ne 0) { throw "Failed installing PyInstaller into $VenvDir" }
    }

    if (Test-Path -LiteralPath $AppDir) {
        Remove-Item -LiteralPath $AppDir -Recurse -Force
    }
    # Clean legacy --onefile DeadlockCoach.exe if present in ReleaseDir
    $LegacyOnefileExe = Join-Path $ReleaseDir "DeadlockCoach.exe"
    if (Test-Path -LiteralPath $LegacyOnefileExe) {
        Remove-Item -LiteralPath $LegacyOnefileExe -Force
    }

    Push-Location $RepoRoot
    try {
        & $PyiExe `
            --noconfirm `
            --clean `
            --onedir `
            --contents-directory _internal `
            --windowed `
            --name DeadlockCoach `
            --icon $IconPath `
            --distpath $ReleaseDir `
            --workpath (Join-Path $BuildDir "pyi_work") `
            --specpath (Join-Path $BuildDir "pyi_spec") `
            --collect-all winocr `
            --collect-submodules winrt `
            --collect-binaries winrt `
            --hidden-import deadlock.live_overlay `
            --hidden-import deadlock.tab_vision `
            --hidden-import deadlock.item_recommender `
            --hidden-import deadlock.api_client `
            --hidden-import deadlock.contact_sheets `
            --hidden-import deadlock.steam_local `
            --exclude-module duckdb `
            --exclude-module tkinter `
            --exclude-module unittest `
            --exclude-module pytest `
            --exclude-module matplotlib `
            --exclude-module scipy `
            (Join-Path $RepoRoot "desktop_main.py")
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed with exit code $LASTEXITCODE" }
    } finally {
        Pop-Location
    }
}

if (-not $SkipSelfTest) {
    Write-Host "[2b/4] Verifying frozen DeadlockCoach.exe --self-test..."
    $SelfTestJson = Join-Path $BuildDir "selftest.json"
    if (Test-Path -LiteralPath $SelfTestJson) { Remove-Item -LiteralPath $SelfTestJson -Force }
    $proc = Start-Process -FilePath $ExePath -ArgumentList @("--self-test", "--self-test-out", $SelfTestJson) -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) {
        throw "Frozen DeadlockCoach.exe --self-test exited with code $($proc.ExitCode)"
    }
    if (-not (Test-Path -LiteralPath $SelfTestJson)) {
        throw "Frozen DeadlockCoach.exe --self-test did not produce $SelfTestJson"
    }
    $st = Get-Content -LiteralPath $SelfTestJson -Raw | ConvertFrom-Json
    Write-Host ("  Self-Test OK={0} | Frozen={1} | WinRT OCR={2} | StudioDrift={3}px | {4}ms" -f $st.ok, $st.frozen, $st.ocr_available, $st.max_studio_optical_drift_px, $st.elapsed_ms)
    if (-not $st.ok) { throw "DeadlockCoach.exe --self-test reported ok=false" }

    Write-Host "[2c/4] Verifying frozen DeadlockCoach.exe --gui-smoke-test (real Win32 window + tray + quit)..."
    $guiProc = Start-Process -FilePath $ExePath -ArgumentList @("--gui-smoke-test") -Wait -PassThru -NoNewWindow
    if ($guiProc.ExitCode -ne 0) {
        throw "Frozen DeadlockCoach.exe --gui-smoke-test exited with code $($guiProc.ExitCode)"
    }
    Write-Host "  Live Win32 GUI + tray smoke test passed (exit 0)."

    Write-Host "[2d/4] Verifying frozen DeadlockCoach.exe --worker-smoke-test (on-demand ML/OCR engine load & offload)..."
    $wkProc = Start-Process -FilePath $ExePath -ArgumentList @("--worker-smoke-test") -Wait -PassThru -NoNewWindow
    if ($wkProc.ExitCode -ne 0) {
        throw "Frozen DeadlockCoach.exe --worker-smoke-test exited with code $($wkProc.ExitCode)"
    }
    Write-Host "  On-demand --hud-worker smoke test passed (exit 0)."
}

# 3. Compile native C++20 MSI CustomAction DLL & zero-WiX multi-file MSI Builder via VS 2022 cl.exe
Write-Host "[3/4] Compiling native Win32 multi-file MSI builder and CustomAction DLL..."
$vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
$vsRoot = if (Test-Path -LiteralPath $vswhere) { (& $vswhere -latest -property installationPath | Select-Object -First 1) } else { $null }
if (-not $vsRoot) {
    $vsRoot = "C:\Program Files\Microsoft Visual Studio\2022\Community"
}
$vcvars = Join-Path $vsRoot "VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path -LiteralPath $vcvars)) {
    throw "Visual Studio 2022 vcvars64.bat not found at $vcvars"
}

$ObjDir = Join-Path $BuildDir "msi_obj"
New-Item -ItemType Directory -Path $ObjDir -Force | Out-Null

$CaCpp = Join-Path $RepoRoot "tools\msi_custom_action.cpp"
$CaDef = Join-Path $RepoRoot "tools\msi_custom_action.def"
$MakeMsiCpp = Join-Path $RepoRoot "tools\make_msi.cpp"

$compileBat = Join-Path $BuildDir "compile_msi_tools.cmd"
@(
    "@echo off"
    "call `"$vcvars`" >nul"
    "if errorlevel 1 exit /b 1"
    "cl /nologo /W4 /O2 /MT /EHsc /std:c++20 /DUNICODE /D_UNICODE /Fo`"$ObjDir\\`" /LD `"$CaCpp`" /link /DEF:`"$CaDef`" /OUT:`"$CaDllPath`" msi.lib advapi32.lib user32.lib"
    "if errorlevel 1 exit /b 1"
    "cl /nologo /W4 /O2 /MT /EHsc /std:c++20 /DUNICODE /D_UNICODE /Fo`"$ObjDir\\`" `"$MakeMsiCpp`" /link /OUT:`"$BuilderPath`" msi.lib ole32.lib shell32.lib user32.lib advapi32.lib"
    "if errorlevel 1 exit /b 1"
) | Set-Content -LiteralPath $compileBat -Encoding ASCII

& cmd.exe /d /c "`"$compileBat`""
if ($LASTEXITCODE -ne 0) {
    throw "MSVC compilation of MSI tools failed with exit code $LASTEXITCODE"
}

# 4. Assemble per-user Windows Installer .msi
Write-Host "[4/4] Building $MsiPath..."
foreach ($f in @($ExePath, $CaDllPath, $BuilderPath, $LicensePath, $ReadmePath, $IconPath)) {
    if (-not (Test-Path -LiteralPath $f)) { throw "Required packaging input missing: $f" }
}

& $BuilderPath `
    --out $MsiPath `
    --version $Version `
    --app-dir $AppDir `
    --license $LicensePath `
    --readme $ReadmePath `
    --icon $IconPath `
    --ca-dll $CaDllPath
if ($LASTEXITCODE -ne 0) {
    throw "deadlock_make_msi.exe failed with exit code $LASTEXITCODE"
}

$appBytes = (Get-ChildItem -LiteralPath $AppDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
$appMb = [Math]::Round($appBytes / 1MB, 2)
$msiMb = [Math]::Round((Get-Item -LiteralPath $MsiPath).Length / 1MB, 2)
$sha256 = (Get-FileHash -LiteralPath $MsiPath -Algorithm SHA256).Hash.ToUpperInvariant()
Write-Host ("App Dir Size: {0} MB" -f $appMb)
Write-Host ("MSI Size:     {0} MB" -f $msiMb)
Write-Host ("SHA-256:      {0}" -f $sha256)

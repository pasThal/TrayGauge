param(
    [ValidateSet('x64', 'x86')][string]$Arch = 'x64',
    [ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version = '0.1.0',
    [switch]$SmokeInstall
)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
$bits = python -c "import struct; print(struct.calcsize('P') * 8)"
if ($LASTEXITCODE -ne 0 -or $bits -ne $(if ($Arch -eq 'x64') { '64' } else { '32' })) {
    throw "Select the matching $Arch Python interpreter before building."
}

python -m pip install -r requirements-build.txt
if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
python -m PyInstaller --clean --noconfirm TrayGauge.spec
if ($LASTEXITCODE) { throw 'PyInstaller failed.' }

$helper = Join-Path $PWD 'dist/TrayGauge/TrayGaugeAuth.exe'
$tempDir = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
$preview = Join-Path $tempDir "traygauge-$Arch-preview.png"
Remove-Item $preview -ErrorAction SilentlyContinue
& $helper --preview $preview
if ($LASTEXITCODE -or -not (Test-Path $preview)) { throw 'Frozen helper smoke test failed.' }

$bootstrapper = Join-Path $PSScriptRoot 'MicrosoftEdgeWebview2Setup.exe'
Invoke-WebRequest -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $bootstrapper
$signature = Get-AuthenticodeSignature $bootstrapper
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation') {
    throw 'The WebView2 bootstrapper must have a valid Microsoft signature.'
}

$iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue
if ($iscc) {
    $compiler = $iscc.Source
} else {
    $compiler = Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6/ISCC.exe'
}
if (-not (Test-Path $compiler)) { throw 'Install Inno Setup 6 first.' }
& $compiler "/DBuildArch=$Arch" "/DAppVersion=$Version" 'installer/TrayGauge.iss'
if ($LASTEXITCODE) { throw 'Inno Setup compilation failed.' }

$setup = Join-Path $PWD "release/TrayGauge-Setup-$Arch.exe"
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -Encoding ascii "$setup.sha256" "$hash  TrayGauge-Setup-$Arch.exe"

if ($SmokeInstall) {
    $target = Join-Path ([IO.Path]::GetTempPath()) "TrayGauge-smoke-$Arch"
    $installedPreview = Join-Path $target 'installed-preview.png'
    $install = Start-Process $setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/DIR=`"$target`"" -Wait -PassThru
    if ($install.ExitCode) { throw "Installer exited with $($install.ExitCode)." }
    try {
        $startup = Start-Process (Join-Path $target 'TrayGauge.exe') -ArgumentList '--preview', "`"$installedPreview`"" -Wait -PassThru
        if ($startup.ExitCode -or -not (Test-Path $installedPreview)) { throw 'Installed launcher smoke test failed.' }
        Remove-Item $installedPreview
    } finally {
        $uninstall = Start-Process (Join-Path $target 'unins000.exe') -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait -PassThru
        if ($uninstall.ExitCode -or (Test-Path (Join-Path $target 'TrayGauge.exe'))) { throw 'Uninstall smoke test failed.' }
    }
}

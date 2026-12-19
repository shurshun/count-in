# Run on an ephemeral Windows runner, in a path with spaces.
$ErrorActionPreference = 'Stop'
$version = (uv version --short).Trim()
$bundle = if ($version.Contains('.dev')) { 'Count-In Dev' } else { 'Count-In' }
$compiler = Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'
if (!(Test-Path $compiler)) { throw 'Inno Setup 6 is required' }
& $compiler /Qp "/DBundle=$bundle" "/DVersion=$version" packaging\installer.iss
if ($LASTEXITCODE) { throw 'Installer compilation failed' }
$root = Join-Path $env:RUNNER_TEMP "Installer test $bundle"
$flags = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'
$install = Start-Process .\Count-In-windows-x64.exe -ArgumentList "$flags /DIR=`"$root`"" -PassThru -Wait
if ($install.ExitCode) { throw "Setup failed: $($install.ExitCode)" }
try {
    $actual = & "$root\app\countin.exe" --version
    if ($LASTEXITCODE -or $actual -ne $version) { throw "Unexpected installed version: $actual" }
    $shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) "$bundle.lnk"
    if ((New-Object -ComObject WScript.Shell).CreateShortcut($shortcut).TargetPath -ne "$root\app\Count-In.exe") {
        throw 'Invalid Start menu shortcut'
    }
    $env:COUNTIN_SMOKE = '1'
    $env:QT_QPA_PLATFORM = 'offscreen'
    $env:COUNTIN_ASSETS = Join-Path $PWD 'models'
    $run = Start-Process "$root\app\Count-In.exe" -PassThru -Wait
    if ($run.ExitCode) { throw "Installed playback failed: $($run.ExitCode)" }
} finally {
    $remove = Start-Process "$root\unins000.exe" -ArgumentList $flags -PassThru -Wait
    if ($remove.ExitCode -or (Test-Path "$root\app\Count-In.exe")) { throw 'Uninstall failed' }
}

# Wrap the already built and smoke-tested portable ZIP in one offline Windows GUI executable.
# This step does not download a runtime or alter the original ZIP/SHA256SUMS.txt assets.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^v\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$')]
    [string]$Version,
    [Parameter(Mandatory)][string]$Archive,
    [string]$OutputDir = 'dist',
    [string]$RepoRoot = '.'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT') { throw 'The single executable must be built on Windows.' }
$repoPath = (Resolve-Path -LiteralPath $RepoRoot).ProviderPath
$archivePath = (Resolve-Path -LiteralPath $Archive).ProviderPath
$destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
$archiveName = "chatgpt-account-console-$Version-windows-x64.zip"
if ([IO.Path]::GetFileName($archivePath) -cne $archiveName) { throw "Expected portable archive: $archiveName" }
$manifestPath = Join-Path (Split-Path -Parent $archivePath) 'SHA256SUMS.txt'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw 'The portable ZIP SHA256SUMS.txt is missing.' }
$hash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
$lines = @([IO.File]::ReadAllLines($manifestPath, [Text.Encoding]::UTF8))
if ($lines.Count -ne 1 -or $lines[0] -cne "$hash  $archiveName") {
    throw 'SHA256SUMS.txt must contain exactly the verified portable ZIP entry.'
}
$exeName = "chatgpt-account-console-$Version-windows-x64.exe"
$output = Join-Path $destination $exeName
$singleManifest = Join-Path $destination 'SINGLE_EXE_SHA256SUMS.txt'
foreach ($path in @($output, $singleManifest)) {
    if (Test-Path -LiteralPath $path) { throw "Release asset already exists: $path" }
}
$source = Join-Path $repoPath 'launcher/SingleFileLauncher.cs'
$builder = Join-Path $repoPath 'scripts/build-embedded-zip-exe.ps1'
$applicationIcon = Join-Path $repoPath 'assets/app.ico'
& $builder -Source $source -Archive $archivePath -ExpectedSha256 $hash -Output $output -IconPath $applicationIcon
$exeHash = (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash.ToLowerInvariant()
[IO.File]::WriteAllText($singleManifest, "$exeHash  $exeName" + [char]10, [Text.UTF8Encoding]::new($false))
Write-Output "Built single-file release $exeName (portable ZIP SHA-256 $hash)"

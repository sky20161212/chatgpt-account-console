# Build an offline .NET Framework x64 GUI bootstrapper with a verified ZIP resource.
# Example: ./build-embedded-zip-exe.ps1 -Source launcher.cs -Archive app.zip -ExpectedSha256 <hash> -Output app.exe
# -IconPath optionally embeds the specified Windows ICO as the executable icon.
# -InstallTo vendors this reusable tool into a repository without compiling anything.
[CmdletBinding(DefaultParameterSetName = 'Build')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Build')][string]$Source,
    [Parameter(Mandatory, ParameterSetName = 'Build')][string]$Archive,
    [Parameter(Mandatory, ParameterSetName = 'Build')][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ExpectedSha256,
    [Parameter(Mandatory, ParameterSetName = 'Build')][string]$Output,
    [Parameter(ParameterSetName = 'Build')][ValidateNotNullOrEmpty()][string]$IconPath,
    [Parameter(Mandatory, ParameterSetName = 'Install')][string]$InstallTo
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if ($PSCmdlet.ParameterSetName -eq 'Install') {
    $vendorPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallTo)
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $vendorPath))
    Copy-Item -LiteralPath $PSCommandPath -Destination $vendorPath
    Write-Output "Vendored reusable embedded-ZIP compiler to $vendorPath"
    return
}
if ($env:OS -ne 'Windows_NT') { throw 'The embedded ZIP executable must be built on Windows.' }
$iconArgument = $null
if ($PSBoundParameters.ContainsKey('IconPath')) {
    if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) { throw "Application icon not found: $IconPath" }
    $iconFile = (Resolve-Path -LiteralPath $IconPath).ProviderPath
    $iconArgument = "/win32icon:$iconFile"
}
$sourcePath = (Resolve-Path -LiteralPath $Source).ProviderPath
$archivePath = (Resolve-Path -LiteralPath $Archive).ProviderPath
$outputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
if ($archivePath.Contains(',')) { throw 'The resource archive path cannot contain a comma (csc resource syntax).' }
if ([IO.Path]::GetExtension($outputPath) -ne '.exe') { throw 'Output must have the .exe extension.' }
if (Test-Path -LiteralPath $outputPath) { throw "Output already exists: $outputPath" }
$hash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($hash -ne $ExpectedSha256.ToLowerInvariant()) { throw 'Embedded ZIP SHA-256 verification failed.' }
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) { throw "Windows .NET Framework compiler not found: $compiler" }

$temporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$stage = Join-Path $temporaryRoot ('embedded-zip-exe-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stage)
try {
    $identity = Join-Path $stage 'PayloadIdentity.cs'
    [IO.File]::WriteAllText($identity,
        "internal static class PayloadIdentity { internal const string Sha256 = `"$hash`"; }",
        [Text.UTF8Encoding]::new($false))
    $stagedExe = Join-Path $stage 'application.exe'
    $arguments = @(
        '/nologo', '/target:winexe', '/platform:x64', '/optimize+', '/codepage:65001',
        '/r:System.Windows.Forms.dll', '/r:System.IO.Compression.dll',
        '/r:System.IO.Compression.FileSystem.dll', '/r:System.Security.dll',
        "/resource:$archivePath,portable.zip", "/out:$stagedExe", $sourcePath, $identity
    )
    if ($iconArgument) { $arguments += $iconArgument }
    & $compiler @arguments
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $stagedExe -PathType Leaf)) {
        throw "Embedded ZIP executable compilation failed: $LASTEXITCODE"
    }
    # Verify the source payload again before publishing the compiler output.
    if ((Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $hash) {
        throw 'The embedded ZIP changed during compilation.'
    }
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $outputPath))
    [IO.File]::Copy($stagedExe, $outputPath, $false)
    Write-Output "Built $outputPath with ZIP SHA-256 $hash"
}
finally {
    $resolvedStage = (Resolve-Path -LiteralPath $stage).ProviderPath
    if ($resolvedStage -ne $stage -or (Split-Path -Parent $resolvedStage).TrimEnd('\') -ne $temporaryRoot.TrimEnd('\')) {
        throw 'Refusing to clean an unexpected compiler staging path.'
    }
    if ((Get-Item -LiteralPath $resolvedStage -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Refusing to clean a reparse-point staging directory.'
    }
    Remove-Item -LiteralPath $resolvedStage -Recurse -Force
}

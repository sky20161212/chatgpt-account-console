# Build the Windows x64 portable package using only the committed release inputs.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^v\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$')]
    [string]$Version,
    [string]$OutputDir = 'dist',
    [string]$RepoRoot = '.',
    [string]$HostPython = 'python',
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$PythonVersion = '3.13.17',
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string]$PythonSha256 = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

if ($env:OS -ne 'Windows_NT') {
    throw 'The portable archive must be built on Windows.'
}
$repoPath = (Resolve-Path -LiteralPath $RepoRoot).ProviderPath
$destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
$archiveName = "chatgpt-account-console-$Version-windows-x64.zip"
foreach ($asset in @($archiveName, 'SHA256SUMS.txt')) {
    if (Test-Path -LiteralPath (Join-Path $destination $asset)) {
        throw "Release asset already exists: $asset"
    }
}

# Explicit files only. Keep this list narrow even when other files are tracked.
$appFiles = @(
    'LICENSE',
    'README.md',
    'docs/deployment.md',
    '先看这里.txt',
    'app.py',
    'lan_access.py',
    'task_pool.py',
    'config_store.py',
    'task_history.py',
    'history_service.py',
    'index.html',
    'assets/app.svg',
    'mail_bridge.py',
    'recovery_store.py',
    'requirements.txt',
    'config.example.json',
    'accounts.example.txt',
    'rebind_tasks.example.txt',
    'start.bat',
    'start.sh',
    'extras/pyops.py',
    'extras/gpt2fa/LICENSE',
    'extras/gpt2fa/__init__.py',
    'extras/gpt2fa/chatgpt_ops.py',
    'extras/gpt2fa/email_rebind.py',
    'extras/gpt2fa/fingerprint.py',
    'extras/gpt2fa/logout_all.py',
    'extras/gpt2fa/oauth_codex.py',
    'extras/gpt2fa/protocol_login.py',
    'extras/gpt2fa/rebind.py',
    'extras/gpt2fa/sentinel.py',
    'extras/gpt2fa/totp.py'
)
$iconRelativePath = 'assets/app.ico'
$sourceFiles = $appFiles + @($iconRelativePath, 'launcher/ConsoleLauncher.cs', 'launcher/build.ps1')
$commit = & git -C $repoPath rev-parse --verify HEAD
if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[a-f0-9]{40}$') {
    throw 'Cannot resolve the source commit.'
}

$pythonMinor = $PythonVersion.Substring(0, $PythonVersion.LastIndexOf('.'))
if ($PythonVersion -ne '3.13.17' -and -not $PSBoundParameters.ContainsKey('PythonSha256')) {
    throw 'Supply the verified PythonSha256 when overriding PythonVersion.'
}
$hostBuild = & $HostPython -c 'import platform, sys; print(sys.version_info.major, sys.version_info.minor, platform.machine().lower())'
$expectedHost = $pythonMinor.Replace('.', ' ') + ' amd64'
if ($LASTEXITCODE -ne 0 -or $hostBuild -ne $expectedHost) {
    throw "The build host must use Windows x64 Python $pythonMinor to select compatible binary wheels."
}

$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$stageRoot = Join-Path $tempRoot ('python-console-release-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stageRoot)
try {
    $sourceArchive = Join-Path $stageRoot 'source.zip'
    $sourceRoot = Join-Path $stageRoot 'source'
    $packageRoot = Join-Path $stageRoot 'package'
    & git -C $repoPath archive --format=zip "--output=$sourceArchive" $commit -- @sourceFiles
    if ($LASTEXITCODE -ne 0) { throw 'Unable to archive the committed release inputs.' }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($sourceArchive, $sourceRoot)
    foreach ($relativePath in $appFiles) {
        $source = Join-Path $sourceRoot $relativePath
        $target = Join-Path $packageRoot $relativePath
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Missing committed release input: $relativePath"
        }
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $target))
        Copy-Item -LiteralPath $source -Destination $target
    }

    $launcherRoot = Join-Path $sourceRoot 'launcher'
    & (Join-Path $launcherRoot 'build.ps1') -IconPath (Join-Path $sourceRoot $iconRelativePath)
    $launcher = Join-Path $launcherRoot 'ChatGPT-Console-Launcher.exe'
    Copy-Item -LiteralPath $launcher -Destination (Join-Path $packageRoot 'ChatGPT账号运维台.exe')

    $pythonUri = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
    $pythonArchive = Join-Path $stageRoot 'python-embed.zip'
    Invoke-WebRequest -Uri $pythonUri -OutFile $pythonArchive
    $actualPythonHash = (Get-FileHash -LiteralPath $pythonArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualPythonHash -ne $PythonSha256.ToLowerInvariant()) {
        throw 'Embedded Python SHA-256 verification failed.'
    }

    $runtimeRoot = Join-Path $packageRoot 'runtime/python'
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $runtimeRoot))
    [IO.Compression.ZipFile]::ExtractToDirectory($pythonArchive, $runtimeRoot)
    $pythonAbi = $pythonMinor.Replace('.', '')
    $pathFile = Join-Path $runtimeRoot "python$pythonAbi._pth"
    if (-not (Test-Path -LiteralPath $pathFile -PathType Leaf)) {
        throw 'The embedded Python import-path configuration is missing.'
    }
    $sitePackages = Join-Path $runtimeRoot 'Lib/site-packages'
    $requirements = Join-Path $packageRoot 'requirements.txt'
    $pipArgs = @(
        '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check',
        '--only-binary=:all:', '--no-compile', '--target', $sitePackages, '-r', $requirements
    )
    & $HostPython @pipArgs
    if ($LASTEXITCODE -ne 0) { throw 'Binary dependency installation failed.' }

    # The import paths are relative to python.exe so the archive can be moved.
    $pathEntries = @("python$pythonAbi.zip", '.', 'Lib\site-packages', '..\..', '..\..\extras')
    [IO.File]::WriteAllLines($pathFile, $pathEntries, [Text.Encoding]::ASCII)

    $embeddedPython = Join-Path $runtimeRoot 'python.exe'
    $verifiedVersion = & $embeddedPython -X utf8 -B -c 'import platform; print(platform.python_version())'
    if ($LASTEXITCODE -ne 0 -or $verifiedVersion -ne $PythonVersion) {
        throw 'Embedded Python version does not match the selected download.'
    }
    $readDependencies = @'
import json
import sys
from importlib.metadata import distributions

packages = sorted(
    (dist.metadata["Name"].lower().replace("-", "_"), dist.version)
    for dist in distributions(path=[sys.argv[1]])
)
print(json.dumps(dict(packages)))
'@
    $readDependenciesPath = Join-Path $stageRoot 'read-dependencies.py'
    [IO.File]::WriteAllText($readDependenciesPath, $readDependencies, [Text.Encoding]::ASCII)
    $packageJson = & $embeddedPython -X utf8 -B $readDependenciesPath $sitePackages
    if ($LASTEXITCODE -ne 0) { throw 'Unable to read embedded dependency metadata.' }
    $packages = $packageJson | ConvertFrom-Json
    if (-not $packages.PSObject.Properties['curl_cffi']) {
        throw 'The embedded runtime is missing curl_cffi.'
    }
    $buildInfo = [ordered]@{
        release = $Version
        commit = $commit
        platform = 'windows-x64'
        python = [ordered]@{
            version = $PythonVersion
            download = $pythonUri
            sha256 = $actualPythonHash
        }
        dependencies = $packages
    }
    $utf8 = [Text.UTF8Encoding]::new($false)
    $buildInfoPath = Join-Path $packageRoot 'build-info.json'
    $buildInfoJson = ($buildInfo | ConvertTo-Json -Depth 4) + [Environment]::NewLine
    [IO.File]::WriteAllText($buildInfoPath, $buildInfoJson, $utf8)

    $stagedArchive = Join-Path $stageRoot $archiveName
    [IO.Compression.ZipFile]::CreateFromDirectory(
        $packageRoot, $stagedArchive, [IO.Compression.CompressionLevel]::Optimal, $false, $utf8
    )
    $stagedSums = Join-Path $stageRoot 'SHA256SUMS.txt'
    $archiveHash = (Get-FileHash -LiteralPath $stagedArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText($stagedSums, "$archiveHash  $archiveName" + [char]10, $utf8)

    [void][IO.Directory]::CreateDirectory($destination)
    [IO.File]::Copy($stagedArchive, (Join-Path $destination $archiveName), $false)
    [IO.File]::Copy($stagedSums, (Join-Path $destination 'SHA256SUMS.txt'), $false)
    Write-Output "Built $archiveName from $commit"
}
finally {
    $resolvedStage = (Resolve-Path -LiteralPath $stageRoot).ProviderPath
    if ($resolvedStage -ne $stageRoot -or (Split-Path -Parent $resolvedStage).TrimEnd('\') -ne $tempRoot.TrimEnd('\')) {
        throw 'Refusing to remove a staging path outside the build temp directory.'
    }
    Remove-Item -LiteralPath $resolvedStage -Recurse -Force
}

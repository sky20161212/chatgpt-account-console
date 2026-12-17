[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$IconPath = (Join-Path $PSScriptRoot '../assets/app.ico')
)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) { throw "Application icon not found: $IconPath" }
$iconFile = (Resolve-Path -LiteralPath $IconPath).ProviderPath
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $compiler)) { throw "compiler not found: $compiler" }
$out = Join-Path $here 'ChatGPT-Console-Launcher.exe'
& $compiler /nologo /target:winexe /optimize+ /codepage:65001 /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Runtime.Serialization.dll /r:System.Xml.Linq.dll "/win32icon:$iconFile" "/out:$out" (Join-Path $here 'ConsoleLauncher.cs')
if ($LASTEXITCODE -ne 0) { throw "compile failed: $LASTEXITCODE" }
Write-Output "OK $out"

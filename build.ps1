param(
  [string]$RepoUrl = $env:FREEODWIKI_REPO,
  [string]$SourceDir = $env:FREEODWIKI_SRC,
  [string]$OutDir = $env:FREEODWIKI_OUT,
  [string]$EpubName = $env:FREEODWIKI_EPUB,
  [string]$PandocPath = $env:PANDOC
)
$ErrorActionPreference = "Stop"
if (-not $RepoUrl) { $RepoUrl = "https://github.com/SalviaSWC/FreeODwiki" }
if (-not $SourceDir) { $SourceDir = "FreeODwiki" }
if (-not $OutDir) { $OutDir = "output" }
if (-not $EpubName) { $EpubName = "FreeODwiki.epub" }
function Require-Cmd($Name) { if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { throw "Required command not found: $Name" } }
Require-Cmd git
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
  if (Get-Command python3 -ErrorAction SilentlyContinue) { Set-Alias python python3 } else { throw "Required command not found: python/python3" }
}
if ($PandocPath) {
  if (-not (Test-Path -LiteralPath $PandocPath)) { throw "PANDOC path does not exist: $PandocPath" }
  $env:PANDOC = $PandocPath
} elseif (-not (Get-Command pandoc -ErrorAction SilentlyContinue)) {
  $defaultMogan = "C:\Program Files\MoganLab\MoganSTEM-2026.2.6\bin\pandoc.exe"
  if (Test-Path -LiteralPath $defaultMogan) { $env:PANDOC = $defaultMogan } else { throw "pandoc not found. Install pandoc or pass -PandocPath" }
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
if (-not (Test-Path -LiteralPath (Join-Path $SourceDir ".git"))) {
  Write-Host "==> Cloning $RepoUrl into $SourceDir"
  git clone --depth=1 $RepoUrl $SourceDir
} else {
  Write-Host "==> Updating existing $SourceDir"
  git -C $SourceDir pull --ff-only
}
$env:FREEODWIKI_SRC = $SourceDir
$env:FREEODWIKI_OUT = $OutDir
$env:FREEODWIKI_EPUB = $EpubName
$env:FREEODWIKI_BUILD_DIR = "freeodwiki_build"
$env:FREEODWIKI_REPORT = "FreeODwiki_build_report.md"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
python (Join-Path $ScriptDir "build_freeodwiki_epub.py")
Write-Host "==> Done: $(Join-Path $OutDir $EpubName)"
Write-Host "==> Report: $(Join-Path $OutDir 'FreeODwiki_build_report.md')"

# Handby, one line for Windows (PowerShell):  irm <release url>/get.ps1 | iex
# Downloads the release zip and SHA256SUMS, checks the hash, unpacks it in a temp folder and runs install.ps1
# with defaults (no questions; Tailscale is installed if missing and asks for one browser login).
# HANDBY_RELEASE_URL = where the zip + SHA256SUMS are (default: the latest GitHub release).
# HANDBY_SHA256 = the zip's SHA-256 from the release notes / setup page (O-0138 S12): SHA256SUMS comes from the same
# place as the zip, so it proves the download is intact, not that it is genuine; this does, when you set it.
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
# O-0138 A1: the release's GitHub owner/repo, filled in by `scripts/build_release.py --repo owner/handby`. Until then
# it stops here instead of guessing an account that someone else could own.
$repo = 'Peeyushmeher/handby'
if ($repo.StartsWith('__') -and -not $env:HANDBY_RELEASE_URL) {
    throw 'this get.ps1 has no release location set yet (the release build fills it in); set HANDBY_RELEASE_URL' }
$base = if ($env:HANDBY_RELEASE_URL) { $env:HANDBY_RELEASE_URL.TrimEnd('/') } else { "https://github.com/$repo/releases/latest/download" }
$tmp = Join-Path $env:TEMP ('handby-get-' + [guid]::NewGuid())
New-Item -ItemType Directory $tmp | Out-Null
$sums = Join-Path $tmp 'SHA256SUMS'
Invoke-WebRequest "$base/SHA256SUMS" -OutFile $sums -UseBasicParsing
$line = Get-Content $sums | Where-Object { $_ -match '^[0-9a-fA-F]{64}\s+\*?handby-v[\w.\-]+\.zip$' } | Select-Object -Last 1
if (-not $line) { throw "no handby zip listed in $base/SHA256SUMS" }
$want, $name = $line -split '\s+\*?', 2
$zip = Join-Path $tmp $name
Invoke-WebRequest "$base/$name" -OutFile $zip -UseBasicParsing
if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $want.ToUpper()) { throw "$name does not match SHA256SUMS: not installing" }
if ($env:HANDBY_SHA256 -and (Get-FileHash $zip -Algorithm SHA256).Hash -ne $env:HANDBY_SHA256.ToUpper()) {
    throw "$name is not the release you were given (HANDBY_SHA256 differs): not installing" }
Expand-Archive $zip -DestinationPath $tmp
$dir = Get-ChildItem $tmp -Directory | Select-Object -First 1
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dir.FullName 'install.ps1') -Yes --non-interactive

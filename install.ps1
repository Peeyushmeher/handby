<#
Handby one-command Windows installer. Download it, read it, then run it:
    powershell -ExecutionPolicy Bypass -File .\install.ps1

What it does, in order (it stops at the first error):
  1. Finds Python 3.12+ (installs Python 3.13 with winget if missing; asks first).
  2. Checks the SHA-256 of every download (livekit-server, Kokoro voice models) before installing anything.
  3. Copies the program into -Prefix (default %LOCALAPPDATA%\Handby) and makes a .venv with requirements.txt.
     3b. The AI agent: several installed -> pick one; one -> that one; none -> asks "1) Claude (Claude Code)
         2) ChatGPT (Codex)" (-Agent claude|codex answers it; Enter = Claude) and installs it with its vendor's own
         method (Claude Code: Anthropic's installer, no admin; Codex: npm install -g @openai/codex, Node.js LTS via
         winget first if missing, asks first). Then its browser sign-in.
     3c. Herdr (recommended): the Herdr app + herdr-core (hc), pinned + SHA-256-checked from releases.herdr.dev,
         signature checked; asks first (-Yes agrees, -NoHerdr skips). Never stops the install: if it fails it
         prints how to install Herdr yourself. Herdr updates itself after that.
  4. Runs `handby init` (asks your name, agent, network) with --add-to-path unless -NoPath. A Deepgram key is
     optional: without one, speech-to-text runs on this computer.
  4b. P6: installs the safety helper, a Windows service under its own account (NT SERVICE\HandbyHelper) that holds
      the phone keys, approvals, Stop, the saved card and the LiveKit secret where the AI agent can't reach them.
      One admin (UAC) prompt; it also adds the firewall rules for the helper's programs and moves an existing
      install's state into it (backup kept). Declined: Handby still works, but the agent could undo the gates.
      -AdminInstall also adds the install service, so the agent can install one MSI or winget package per Face ID
      yes (docs/approvals.md "Admin installs"). Opt-in: a clean install asks for it (same admin prompt); -Yes
      does NOT turn it on, and a reinstall adds it only with -AdminInstall. It trusts no phone yet: afterwards run `handby admin pair` at this
      PC (it pairs your phone too). To add it to an existing install, run the installer again with -AdminInstall.
      -AdminScripts (off by default, needs -AdminInstall) also lets the agent run one PowerShell script as SYSTEM per
      Face ID yes; the phone shows the whole script. Run the installer again without it to turn scripts off.
  5. LAN mode without the helper: adds Windows Firewall rules, Private profile + local subnet only (admin prompt).
  6. Adds a logon task for this user only (no admin) unless -NoAutostart.
  7. Runs `handby doctor`.
  8. Adds the Handby app (tray icon, Start menu, Desktop, starts at logon), starts Handby and opens the app's window
     (QR code for the iPhone camera) unless -NoOpen.
Contacts only: github.com (+ its download host), pypi.org / files.pythonhosted.org, winget's sources if Python
is missing, and claude.ai (Claude Code's installer) or npmjs.org + winget (Codex, Node.js) if no agent is
installed. -Offline contacts nothing and takes every file from -Source and -Downloads.

-Yes answers yes to every question (Python install, firewall rules); for agents and CI. The firewall
step still shows Windows' own admin (UAC) prompt, which only a person can click.
-Agent claude|codex (or --agent) picks the AI (Claude Code, or ChatGPT's Codex) without asking.
Any argument it does not know is passed to `handby init` (e.g. --non-interactive --network lan).
#>
param(
    [string]$Prefix,
    [string]$HomeDir,
    [string]$Source,
    [string]$Downloads,
    [switch]$Offline,
    [switch]$NoAutostart,
    [switch]$NoFirewall,
    [switch]$NoHelper,
    [switch]$AdminInstall,
    [switch]$AdminScripts,
    [switch]$NoHerdr,
    [switch]$NoPath,
    [switch]$NoOpen,
    [switch]$Yes,
    [ValidateSet('', 'claude', 'codex')][string]$Agent = '',
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$InitArgs
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # PS 5.1's progress bar makes downloads many times slower
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$AppName = 'Handby'; $AppSlug = 'handby'  # must match relay/naming.py (tests/e2e_install.py checks)
# ponytail: no tagged release yet; Task 13 fills this. Until then run install.ps1 from an extracted release/checkout.
$Release = @{ Url = ''; Sha256 = '' }
$Pins = @(
    # sourced: GitHub's published asset digest for livekit v1.13.11
    @{ Name = 'livekit_1.13.11_windows_amd64.zip'; To = 'bin'
       Url = 'https://github.com/livekit/livekit/releases/download/v1.13.11/livekit_1.13.11_windows_amd64.zip'
       Sha256 = '5d071ea43339f0140d24a66f0b2ff8a7bf6c4d0dceb19b30abca835670213667' },
    # computed 2026-11-20 from the release files (GitHub lists no digest for these older assets)
    @{ Name = 'kokoro-v1.0.onnx'; To = 'models'
       Url = 'https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx'
       Sha256 = '7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5' },
    @{ Name = 'voices-v1.0.bin'; To = 'models'
       Url = 'https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin'
       Sha256 = 'bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d' },
    # P6 safety helper's interpreter. sourced: python.org API sha256_sum; a download matched it on 2026-11-26.
    # install_win.py checks it again after copying it into Program Files (same pin; a test checks they match).
    @{ Name = 'python-3.13.17-embed-amd64.zip'; To = 'helper'
       Url = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip'
       Sha256 = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38' }
)
if (-not $Prefix) { $Prefix = Join-Path $env:LOCALAPPDATA $AppName }
if (-not $HomeDir) { $HomeDir = Join-Path $env:USERPROFILE ".$AppSlug" }
$fresh = -not (Test-Path -LiteralPath (Join-Path $HomeDir 'config.json'))  # O-0220: a clean install
if (-not $Downloads) { $Downloads = Join-Path $env:TEMP "$AppSlug-downloads" }
if (-not $InitArgs) { $InitArgs = @() }

function Say($m) { Write-Host "==> $m" }
function Confirm-Step($q) {
    if ($Yes) { Say "$q yes (-Yes)"; return $true }  # agent shells have no console to answer Read-Host
    $a = Read-Host "$q [Y/n]"; return ($a -eq '' -or $a -match '^[yY]')
}
function Invoke-Native {
    # native exit codes do not throw in PS 5.1
    $exe, $rest = $args
    & $exe @rest
    if ($LASTEXITCODE -ne 0) { throw "$exe failed (exit $LASTEXITCODE)" }
}
function Get-Sha256($f) { (Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() }
function Get-Verified($name, $url, $sha) {
    $f = Join-Path $Downloads $name
    $fetched = $false
    if (-not (Test-Path -LiteralPath $f)) {
        if ($Offline) { throw "-Offline: $name is not in $Downloads" }
        Say "downloading $url"
        Invoke-WebRequest -Uri $url -OutFile "$f.part" -UseBasicParsing
        Move-Item -LiteralPath "$f.part" $f -Force
        $fetched = $true
    }
    $got = Get-Sha256 $f
    if ($got -ne $sha) {
        if ($fetched) { Remove-Item -LiteralPath $f }
        throw "SHA-256 mismatch for $name (got $got, pinned $sha). Nothing was installed."
    }
    return $f
}
function Find-Python {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try {
        foreach ($c in @(@('py', '-3.13'), @('py', '-3'), @('python'))) {
            if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
            $pre = @($c | Select-Object -Skip 1)
            $v = & $c[0] @pre -c "import sys; print(sys.executable if sys.version_info >= (3, 12) else '')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $v) { return ($v | Select-Object -First 1).Trim() }
        }
    } finally { $ErrorActionPreference = $old }
    return $null
}

# 1. Python
$py = Find-Python
if (-not $py) {
    if ($Offline) { throw 'Python 3.12+ not found, and -Offline cannot install it' }
    if (-not (Confirm-Step 'Python 3.12+ not found. Install Python 3.13 with winget (this user only)?')) {
        throw 'Python is needed: install it from python.org, then run this again'
    }
    Invoke-Native winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
    $cand = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'
    $py = if (Test-Path -LiteralPath $cand) { $cand } else { Find-Python }
    if (-not $py) { throw 'Python installed but not found: open a new terminal and run this again' }
}
Say "Python: $py"

# 2. Program source + every download, all verified before anything is installed
if (-not $Source) {
    if ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'relay\main.py'))) {
        $Source = $PSScriptRoot
    } elseif ($Offline -or -not $Release.Url) {
        throw "No program files: download the $AppName release zip, extract it, and run install.ps1 from that folder"
    }
}
New-Item -ItemType Directory -Force $Downloads | Out-Null
if (-not $Source) {
    $zip = Get-Verified "$AppSlug-release.zip" $Release.Url $Release.Sha256
    $x = Join-Path $env:TEMP ("$AppSlug-src-" + [guid]::NewGuid())
    Expand-Archive -LiteralPath $zip -DestinationPath $x
    $Source = (Get-ChildItem -LiteralPath $x -Directory | Where-Object { Test-Path (Join-Path $_.FullName 'relay\main.py') } |
               Select-Object -First 1).FullName
    if (-not $Source) { throw 'release zip has no relay\main.py' }
}
$files = @{}
foreach ($p in $Pins) { $files[$p.Name] = Get-Verified $p.Name $p.Url $p.Sha256 }
Say 'downloads verified (SHA-256)'

# 3. Program + venv
New-Item -ItemType Directory -Force $Prefix | Out-Null
$same = (Resolve-Path -LiteralPath $Source).Path.TrimEnd('\') -eq (Resolve-Path -LiteralPath $Prefix).Path.TrimEnd('\')
if (-not $same) {
    foreach ($d in 'relay', 'bin', 'templates', 'requirements-lock', 'desktop') {
        & robocopy (Join-Path $Source $d) (Join-Path $Prefix $d) /E /XD __pycache__ /XF livekit-server.exe /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "copying $d failed (robocopy $LASTEXITCODE)" }
    }
    foreach ($f in 'requirements.txt', 'LICENSE', 'README.md', 'install.ps1') {
        $s = Join-Path $Source $f
        if (Test-Path -LiteralPath $s) { Copy-Item -LiteralPath $s (Join-Path $Prefix $f) -Force }
    }
}
$vpy = Join-Path $Prefix '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $vpy)) { Say 'creating .venv'; Invoke-Native $py -m venv (Join-Path $Prefix '.venv') }
$pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '-r', (Join-Path $Prefix 'requirements.txt'))
# O-0138 S12: every package (including indirect ones) checked against the hash pinned in requirements-lock
$lock = Join-Path $Prefix 'requirements-lock\win_amd64.txt'
$pyVer = (& $vpy -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
if ((Test-Path -LiteralPath $lock) -and $pyVer -eq '3.13') {
    $pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '--require-hashes', '--only-binary=:all:', '-r', $lock)
    Say 'installing Python packages (each one checked against its pinned SHA-256)'
} else {
    Say "Python $pyVer has no hash lock here: installing the pinned versions without hash checks"
}
if ($Offline) { $pipArgs += @('--no-index', '--find-links', (Join-Path $Downloads 'wheels')) }
Say 'installing Python packages'
Invoke-Native $vpy @pipArgs

$stage = Join-Path $env:TEMP ("$AppSlug-lk-" + [guid]::NewGuid())
try {
    foreach ($p in ($Pins | Where-Object { $_.To -ne 'helper' })) {  # the helper's files go in step 4b
        $dest = if ($p.To -eq 'bin') { Join-Path $Prefix 'bin' } else { Join-Path $HomeDir 'models' }
        New-Item -ItemType Directory -Force $dest | Out-Null
        $src = $files[$p.Name]
        if ($p.Name -like '*.zip') {
            Expand-Archive -LiteralPath $src -DestinationPath $stage -Force
            $src = Join-Path $stage 'livekit-server.exe'
        }
        $to = Join-Path $dest (Split-Path -Leaf $src)
        # skip an identical file: livekit-server.exe is locked while it runs
        if (-not ((Test-Path -LiteralPath $to) -and (Get-Sha256 $to) -eq (Get-Sha256 $src))) {
            Copy-Item -LiteralPath $src $to -Force
        }
    }
} finally { Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue }

# 3b. an AI agent, signed in (O-0135): what is installed, or Claude Code / Codex installed with its vendor's method
#     (asks which; -Agent answers, -Yes agrees to installs), then its browser sign-in. Not fatal: the setup page and
#     doctor say what is left. The choice is saved in $HomeDir for init.
$cli = Join-Path $Prefix "bin\$AppSlug.py"
if (-not $Offline) {
    $saArgs = @('setup-agent', '--home', $HomeDir); if ($Yes) { $saArgs += '--yes' }
    if ($Agent) { $saArgs += @('--agent', $Agent) }
    & $vpy $cli @saArgs
    if ($LASTEXITCODE -ne 0) { Say 'the AI agent step is not finished; the setup page shows what is left' }
    # Claude Code's native installer folder, Node.js and npm's global folder (Codex): on PATH for this run too
    foreach ($d in @((Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:ProgramFiles 'nodejs'), (Join-Path $env:APPDATA 'npm'))) {
        if ((Test-Path -LiteralPath $d) -and ($env:Path -split ';') -notcontains $d) { $env:Path = "$d;$env:Path" }
    }
}

# 3c. Herdr (recommended, O-0168): relay\herdr_install.py fetches the pinned files (SHA-256 + Herdr's Authenticode
#     signature checked) and lays them out as Herdr's own installer does; here, Herdr's own lines for the Start menu
#     entry and the user PATH. Never fatal. HANDBY_HERDR_ROOT (tests only) installs into that folder, no Start menu/PATH.
# >>> herdr
if (-not $NoHerdr) {
    try {
        if (Confirm-Step "Install Herdr (recommended)? A desktop app for terminals and coding agents that keep running; it updates itself from herdr.dev after this.") {
            $hArgs = @((Join-Path $Prefix 'relay\herdr_install.py'), '--downloads', $Downloads)
            if ($Offline) { $hArgs += '--offline' }
            $hOut = & $vpy @hArgs
            $hCode = $LASTEXITCODE
            $hRes = $null
            foreach ($l in @($hOut)) { if ("$l".StartsWith('{')) { $hRes = "$l" | ConvertFrom-Json } else { Write-Host $l } }
            if ($hCode -ne 0 -or -not $hRes) { throw "the Herdr step exited $hCode" }
            if (-not $env:HANDBY_HERDR_ROOT) {
                if ($hRes.installed -contains 'app') {
                    try {  # its own try: a failed shortcut must not skip PATH or say Herdr didn't install
                        $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'Herdr.lnk'))
                        $link.TargetPath = $hRes.app_exe
                        $link.WorkingDirectory = $env:USERPROFILE
                        $link.Description = 'Terminals and coding agents that keep running'
                        $link.Save()
                    } catch { Say "Herdr is installed, but the Start menu entry could not be made ($($_.Exception.Message)): open $($hRes.app_exe)" }
                }
                foreach ($dir in @($(if ($NoPath) { @() } else { $hRes.path }))) {  # -NoPath: no PATH change
                    # the raw user PATH, so %VARIABLES% in it stay unexpanded and keep their type (as Herdr does)
                    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
                    $raw = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
                    $listed = $raw -split ';' | Where-Object { $_.Trim().TrimEnd('\') -ieq $dir.TrimEnd('\') }
                    if (-not $listed) {
                        $kind = if ($key.GetValueNames() -contains 'Path') { $key.GetValueKind('Path') } else { [Microsoft.Win32.RegistryValueKind]::ExpandString }
                        $key.SetValue('Path', $(if ($raw) { "$($raw.TrimEnd(';'));$dir" } else { $dir }), $kind)
                        # setting any user variable tells running programs the environment changed
                        [Environment]::SetEnvironmentVariable('HERDR_INSTALLING', '1', 'User')
                        [Environment]::SetEnvironmentVariable('HERDR_INSTALLING', $null, 'User')
                    }
                    $key.Close()
                    if (($env:Path -split ';') -notcontains $dir) { $env:Path += ";$dir" }
                }
            }
            if ($hRes.installed) { Say 'Herdr is installed: open it from the Start menu' }
        }
    } catch {
        Say "Herdr didn't install ($($_.Exception.Message)). To install it yourself: https://herdr.dev/download/  or in PowerShell: powershell -c `"irm https://releases.herdr.dev/app/install.ps1 | iex`""
    }
}
# <<< herdr

# 4. init (BV_HOME so doctor and the shims use this home; a stray BV_CONFIG would point elsewhere)
$env:BV_HOME = $HomeDir
Remove-Item Env:BV_CONFIG -ErrorAction SilentlyContinue
$cliArgs = @('init', '--home', $HomeDir)  # not $initArgs: PowerShell names are case-insensitive
if (-not $NoPath) { $cliArgs += '--add-to-path' }
Invoke-Native $vpy $cli @cliArgs @InitArgs
# Deepgram is optional: without a key, speech-to-text runs on this computer (local Whisper, step 4c).
# No browser sign-in here any more (it was the step that hung or failed): a key can be pasted on the setup page.
# 4c. the local speech-to-text model (Whisper small), so the first use isn't a long wait
if (-not $Offline) {
    Say 'downloading the voice model for speech-to-text (about 460 MB, once; a few minutes)'
    & $vpy -c 'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from relay.local_stt import LocalSTT; LocalSTT(Path(sys.argv[2]).joinpath(sys.argv[3]))._load()' $Prefix $HomeDir models
    if ($LASTEXITCODE -ne 0) { Say 'could not download the voice model now; it downloads the first time you talk' }
}
$cfgFile = Join-Path $HomeDir 'config.json'
$mode = (Get-Content -LiteralPath $cfgFile -Raw | ConvertFrom-Json).network.mode

# 4b. P6 safety helper: ONE elevated step (relay\helper\install_win.py does all of it: code in Program Files,
#     service, locked data dir, firewall, migration). The elevated process gets a fresh environment and can't print
#     here, so everything goes in the arguments and the result comes back in a log file.
$helper = $false
# O-0220: a clean install sets up every admin-level permission in this one sitting, so offer admin installs in the
# same admin prompt. Opt-in (security review): -Yes never turns it on (it stays off; only a person's answer or
# -AdminInstall does). A reinstall never adds it unasked: running without -AdminInstall turns it off.
if ($fresh -and -not $Yes -and -not $NoHelper -and -not $AdminInstall -and
    (Confirm-Step "Also let the agent install apps for all users, each one only after a Face ID yes on your phone (admin installs)?")) {
    $AdminInstall = $true
}
if (-not $NoHelper) {
    if (Confirm-Step "Install the $AppName safety helper, so the AI agent can't undo its own safety gates (one admin prompt)?") {
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $hlog = Join-Path $env:TEMP "$AppSlug-helper-install.log"
        Remove-Item -LiteralPath $hlog -ErrorAction SilentlyContinue
        $iw = Join-Path $Prefix 'relay\helper\install_win.py'
        $lkZip = $files[($Pins | Where-Object { $_.Name -like 'livekit_*' }).Name]
        $pyZip = $files[($Pins | Where-Object { $_.To -eq 'helper' }).Name]
        $hArgs = "-I `"$iw`" --owner-sid $sid --home `"$HomeDir`" --source `"$Prefix`" --python-zip `"$pyZip`" " +
                 "--livekit-zip `"$lkZip`" --log `"$hlog`""
        if ($Offline) { $hArgs += " --offline-wheels `"$(Join-Path $Downloads 'wheels')`"" }
        if ($AdminInstall) { $hArgs += ' --admin-install' }  # pins no phone: `admin pair` at the PC enrolls one
        if ($AdminInstall -and $AdminScripts) { $hArgs += ' --admin-scripts' }  # O-0222: SYSTEM scripts, opt-in
        try {
            $p = Start-Process -FilePath $vpy -ArgumentList $hArgs -Verb RunAs -Wait -PassThru
            if (Test-Path -LiteralPath $hlog) { Say (Get-Content -LiteralPath $hlog -Raw).Trim() }
            $helper = ($p.ExitCode -eq 0)
        } catch { Say 'the admin prompt was declined' }
        if ($helper) {
            # step U (plan §4): only this user can read their Credential Manager: the saved card and phone key move now
            & $vpy $cli migrate-user
            if ($LASTEXITCODE -ne 0) { Say "the saved card / phone key did not move: run '$AppSlug migrate-user'" }
        }
    }
    if (-not $helper) {
        if ($AdminInstall) { Say 'admin installs not set up: they need the safety helper' }
        Say "safety helper not installed: the agent could undo the safety gates; run the installer again to add it"
    }
}
if ($AdminScripts -and -not $AdminInstall) { Say '-AdminScripts ignored: it needs -AdminInstall' }
if ($NoHelper -and $AdminInstall) { Say '-AdminInstall ignored: admin installs need the safety helper (no -NoHelper)' }
# O-0220: with admin installs, `admin pair` is THE pairing (it also tells the install service to trust that phone)
$adminPair = $helper -and $AdminInstall
function Say-Done($m) {
    if ($adminPair) {
        $m = "Done. Last step, at this PC: open a new terminal and run '$AppSlug admin pair'. Click Yes on the " +
             "admin prompt, scan its code with your iPhone camera and type yes. That pairs your phone and lets it " +
             "approve admin installs (use it instead of the code in the $AppName window)."
    }
    Say $m
}

# 5. firewall (LAN only; the helper's step added its own rules)
if ($mode -eq 'lan' -and -not $NoFirewall -and -not $helper) {
    Say 'LAN mode is for a trusted home network only: on shared Wi-Fi, use Tailscale (re-run with --network tailscale)'
    if (Confirm-Step 'LAN mode: add Windows Firewall rules for Private networks only (admin prompt)?') {
        $fw = Join-Path $Prefix 'relay\firewall.py'
        # elevated processes get a fresh environment and cwd, so everything goes in the arguments
        $p = Start-Process -FilePath $vpy -ArgumentList "`"$fw`" add `"$cfgFile`"" -Verb RunAs -Wait -PassThru
        if ($p.ExitCode -ne 0) { throw "firewall rules not added (exit $($p.ExitCode))" }
        Say 'firewall rules added'
    } else { Say 'skipped firewall rules: the phone cannot reach this PC until they exist' }
}

# 6. autostart
if (-not $NoAutostart) {
    Invoke-Native $vpy -c 'import sys; sys.path.insert(0, sys.argv[1]); from relay import autostart; from relay.config import load_config; autostart.install(load_config(sys.argv[2]))' $Prefix $cfgFile
    Say "$AppName starts when you log on"
}

# 7. doctor
& $vpy $cli doctor
if ($LASTEXITCODE -ne 0) { Say "fix the FIX: lines above, then run '$AppSlug doctor' again" }

# 8. start now (the logon task only runs at the next logon) and open the setup page
if (-not $NoOpen) {
    # O-0172 the Windows app: tray icon, Start menu, Desktop, starts at logon; its window shows the control panel
    & $vpy (Join-Path $Prefix 'desktop\app.py') install --home $HomeDir --no-launch
    $app = $LASTEXITCODE -eq 0
    if (-not $app) {  # fall back to a Desktop icon that opens the control panel in the browser
        Say "the $AppName app could not be built: using a Desktop icon for the control panel instead"
        & $vpy -c 'import sys; sys.path.insert(0, sys.argv[1]); from relay import setup; from relay.config import load_config; print("Desktop icon:", setup.desktop_shortcut(load_config(sys.argv[2])))' $Prefix $cfgFile
    }
    & $vpy $cli up
    if ($LASTEXITCODE -eq 0 -and $app) {
        & $vpy (Join-Path $Prefix 'desktop\app.py') launch --home $HomeDir
        if ($LASTEXITCODE -eq 0) {
            Say-Done "Done. Scan the code in the $AppName window with your iPhone camera. You can close this window."
            exit 0
        }
    }
    if ($LASTEXITCODE -eq 0) { & $vpy $cli pair --wait 60 }
    if ($LASTEXITCODE -eq 0) {
        Say-Done 'Done. Scan the code on the page that just opened with your iPhone camera. You can close this window.'
        exit 0
    }
}
Say-Done "Done. Open a new terminal, then: $AppSlug up   and   $AppSlug pair"

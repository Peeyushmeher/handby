# Installing Handby on a Mac

**Status (2026-11-21): a tester installed v0.1.1 on an Apple Silicon Mac (macOS 15.3). The install,
the login item, `handby doctor` and `handby pair` worked. Voice calls in Tailscale mode failed in v0.1.1
(LiveKit opened no UDP port); v0.1.2 fixes that, and a call on a real Mac is still to be tested.**
Each claim is marked **verified**, **sourced** or **inferred**.

## What you need

- **A Mac with Apple Silicon (M1 or newer) and macOS 15 Sequoia or newer.** Intel Macs and macOS 14
  can't run it. *(sourced, from PyPI and Homebrew, 2026-11-20)*
  - The pinned `onnxruntime 1.32.0` (the voice) ships macOS wheels for arm64 only, and only for macOS 14+.
  - `cryptography 50.0.2` is arm64-only too.
  - LiveKit publishes **no macOS binaries on GitHub** for any release. The only build of the pinned
    `livekit-server 1.13.11` is Homebrew's arm64 bottle, built for macOS 15.
    *(verified: the binary's `LC_BUILD_VERSION` says minos 15.0.)*
- **Python 3.12, 3.13 or 3.14.** If you have none, the installer offers to install Python 3.13: with
  Homebrew if you have it, otherwise python.org's signed installer (it asks for your password).
  Apple's own `/usr/bin/python3` is 3.9 and is skipped. `numpy 2.5.5` has no 3.11 wheel *(sourced)*.
- A Claude (Pro or Max) or ChatGPT account. The installer looks for Claude Code and Codex: several installed, you
  pick one; one, it uses it; none, it asks "Claude or ChatGPT (Codex)?" and installs it with the vendor's method
  (Claude Code: Anthropic's installer; Codex: `npm install -g @openai/codex`, Node.js with Homebrew first if
  missing). The Mac package asks the same in a dialog. `--agent claude|codex` answers in advance. Then its
  browser sign-in, or the setup page's **Sign in** button (UNTESTED ON MAC).
- A Deepgram API key, plus either Tailscale or the same Wi-Fi as your iPhone (see `docs/network.md`).

## Install

1. Download the Handby release zip and double-click it to extract it.
2. In the extracted folder, double-click **Install Handby.command**. Terminal opens and runs `install.sh`.
   The file is not signed yet, so the first time macOS says it can't check it: click **Done**, open
   **System Settings › Privacy & Security**, click **Open Anyway** next to "Install Handby.command", then
   double-click it again. (Or run `bash install.sh` in Terminal from that folder: same thing.)
3. Answer the questions in the Terminal window. `install.sh` asks before it installs anything. In order, it:
   1. checks your Mac;
   2. finds or installs Python;
   3. downloads livekit-server and the Kokoro voice files, and checks each one's SHA-256 before it installs anything;
   4. copies the program to `~/Library/Application Support/Handby` and makes a `.venv` there;
   5. runs `handby init`, which asks your name, agent, network and Deepgram key, and (Claude Code only) marks
      the agent folder trusted in `~/.claude.json`, or Claude Code ignores its speak/show permissions;
   6. adds one line to `~/.zprofile` so new Terminal windows find `handby` (skip this with `--no-path`);
   7. runs `handby doctor`;
   8. adds a login item, so Handby starts now and every time you log in (skip this with `--no-autostart`);
   9. opens the **setup page** in your browser (skip with `--no-open`).
4. On the setup page, do **Allow computer control** first (below), then point the **iPhone Camera** at the big
   code and tap the banner. The page shows whether
   Tailscale, the agent and the phone are OK. You can close Terminal. To open the page again later: `handby pair`
   (or go to `http://127.0.0.1:8787/setup`; it only works on this Mac).

Options: `--prefix DIR`, `--home DIR` (default `~/.handby`), `--downloads DIR`, `--offline` (takes
every file from `--downloads` and contacts nothing), `--no-firewall`, `--yes` (answers yes to every
question; meant for CI). Any other argument goes to `handby init`, e.g. `--non-interactive --network lan`.

**Without questions (scripts, agents):**
`bash install.sh --non-interactive --agent claude --network tailscale --name Ana`. `--non-interactive`
never asks for the Deepgram key. Add it afterwards: run `handby init` again in a Terminal window (Enter keeps
each current answer, then a hidden prompt takes the key), or put `DEEPGRAM_API_KEY=...` in `~/.handby/.env`.
Then restart Handby (below).

**Ports.** TCP 7880, 8787 and 8788 plus UDP 50000-50100 must be free. Pick others with
`--ports LIVEKIT,SPEAK,TOKEN` (on `install.sh` or `handby init`); the UDP range moves with the LiveKit port
(details in [install.md](install.md#5-the-installer)).

**What it contacts** *(from the script)*:
- github.com and its download host (the voice files);
- ghcr.io and pkg-containers.githubusercontent.com (Homebrew's livekit-server bottle; it fetches the
  file directly and doesn't need Homebrew);
- pypi.org and files.pythonhosted.org;
- only if Python is missing: Homebrew or www.python.org.

### Allow computer control (first sitting, about 5 minutes)

macOS lets only a person at the Mac allow these, so the setup page asks for all of them at the start; nothing pops
up later in the middle of a task. Each row has a live check that turns green, an **Ask** button that makes macOS
show its own box (and lists Handby's app in the pane), and **Open settings** for the exact pane:

| Row | What you click | Check |
|---|---|---|
| Accessibility (click, type) | Ask, then switch it on (Mac password / Touch ID) | live |
| Screen & System Audio Recording | Ask, switch it on, then **Restart Handby** (macOS applies it only after a restart) | live |
| Screenshot test | Test; click **Allow** if macOS asks to "bypass the private window picker" (it asks again about once a month) | this run |
| Control System Events, and each installed browser | Ask, then **OK** (a browser opens once) | live while it runs |
| Desktop, Documents, Downloads | Ask, then **OK** for each folder | this run |
| App Management (optional) | Open settings, **+**, add the same app as under Accessibility | none exists |

Not asked: Full Disk Access (nothing needs it). Allowing these does **not** turn computer control on: that is
Settings › Permissions › Computer control, with Face ID on your phone. But the permissions work from the moment
you allow them, and the AI runs as this app, so a misbehaving AI could use them without asking. Still always at the
Mac: password / Touch ID sheets (a .pkg install, an admin-owned app), keychain "allow access" boxes, a new app the
agent scripts for the first time, and the monthly screen-picker Allow. *(Written without a Mac: see the checklist in
the build notes.)* Reopen the step any time: Settings › Allow computer control.

## Things that are different on a Mac

- **Herdr (recommended).** If Herdr isn't installed, the installer shows its one-line install
  (`curl -fsSL https://releases.herdr.dev/app/install.sh | sh`) and goes on. It doesn't install Herdr itself on
  a Mac: Herdr's Mac core is a signed app bundle its own installer sets up. *(Not run on a Mac yet.)*

- **Sleep.** While your iPhone is connected, Handby runs `caffeinate -i`, so the Mac doesn't idle-sleep
  and drop the call. When the phone leaves, caffeinate stops, and it also stops if Handby crashes
  (`-w <pid>`). The display can still sleep. **Closing the lid on battery still sleeps the Mac**: keep
  it open, or plug it in with an external display. *(the code is unit-tested; the e2e checks it on a Mac)*
- **Login item.** This is a LaunchAgent at `~/Library/LaunchAgents/local.handby.plist`. It runs
  `~/.handby/bin/handby up --foreground` and logs to `~/.handby/up.log`.
  - launchd restarts it if it crashes.
  - To restart it (for example after adding the Deepgram key): `launchctl kickstart -k gui/$(id -u)/local.handby`.
  - To remove it: `cd ~/Library/"Application Support"/Handby && .venv/bin/python -c 'from relay import
    autostart; autostart.remove()'`. Or delete the plist and log out.
  - macOS 13+ shows a "Background Items Added" notice the first time. *(inferred)*
  - It keeps the PATH from install time, so it finds `claude` / `codex`. If you install your agent
    later, run `bash install.sh` again.
- **Firewall (LAN mode only).**
  - The macOS Firewall is **off by default**, and then nothing is needed.
  - If it's on, the installer asks for your password once and allows livekit-server and Python.
  - If **"Block all incoming connections"** is on, the phone can't connect, and you have to turn it off
    yourself (System Settings > Network > Firewall > Options).
  - `pf` is never used or changed.
  - The LAN-only scope comes from the binds: both servers listen on this Mac's LAN address and loopback,
    never on all interfaces.
  - `handby doctor` checks all of this. *(the exact `socketfilterfw` output wording is inferred, not yet
    seen on a Mac)*
- **Tailscale.** The Mac app doesn't put `tailscale` on your PATH. Handby falls back to
  `/Applications/Tailscale.app/Contents/MacOS/Tailscale`. *(inferred: that's the app's documented CLI
  location)*
- **python.org Python** ships without CA certificates. The installer runs its
  `Install Certificates.command`. If that didn't happen, `handby doctor` says so, because without the
  certificates Deepgram's TLS connection fails.
- **Boss kit (several agents on herdr-core).** herdr-core 0.1.21 has `macos-aarch64` and `macos-x86_64`
  builds *(sourced: releases.herdr.dev/core/latest.json)*. Nothing has tested the boss kit on a Mac, and
  `install.sh` doesn't install it. The Mac package gives you voice plus one headless agent (Claude Code or
  Codex).

## Uninstall

`handby uninstall` stops Handby and removes the login item, the PATH line in `~/.zprofile`, the Desktop icon and
the voice rules block from your agent's rules file. `--purge` also deletes `~/.handby/`. Then delete the program
folder it prints (`~/Library/Application Support/Handby` by default).

## Verified vs inferred (for maintainers)

| Claim | Status |
|---|---|
| livekit bottle `1268330c…a4478` = 1.13.11, arm64, minos 15.0, code-signed | **verified** (download + Mach-O header, on Windows) |
| python.org 3.13.17 pkg SHA-256 `3053592a…c07e3` | **verified** (download matched the python.org API) |
| Kokoro hashes are the same as install.ps1's | **verified** (test) |
| install.sh parses, passes shellcheck 0.11, refuses non-macOS | **verified** (on Windows, Git Bash) |
| plist shape, launchctl/socketfilterfw argv, caffeinate on/off, doctor lines | **verified** (unit tests; commands faked) |
| install.sh runs end to end on macOS; launchd starts it; doctor; pair | **verified** (v0.1.1, a tester's Mac, macOS 15.3, 2026-11-21) |
| A voice call on a real Mac | **not run yet** (v0.1.1 failed in Tailscale mode: LiveKit had no UDP; fixed in v0.1.2) |
| `socketfilterfw` output wording, Python.app being the binary to allow | inferred |
| macOS 15 Local Network prompt: none needed for incoming connections to a Terminal-started process | inferred |

# Install

Goal: from a clean Windows user account to your first spoken answer in **30 minutes or less**.

Labels used on this page: **verified** = run on the developer's Windows PC. **sourced** = from the vendor's
own page (named). **inferred** = an estimate or a design that has not been run yet.

> **Status.** Every step below ships. A tester installed v0.1.1 on Windows 11 on 2026-11-21: `install.ps1` took
> 31 s, then `handby up` and `handby pair` worked (verified). The minutes per step are targets (inferred).
> On a Mac, follow [install-mac.md](install-mac.md) instead.

## The path, with minutes per step

| # | Step | Minutes (inferred) |
|---|---|---|
| 1 | Have a Claude or ChatGPT account (the installer installs Claude Code or Codex and signs it in) | 5 |
| 2 | Pick the network: Tailscale on PC and phone, or the same home Wi-Fi | 5 (Tailscale) / 1 (LAN) |
| 3 | Create a Deepgram account and an API key | 4 |
| 4 | Install the iPhone app from the TestFlight link | 3 |
| 5 | Run the installer | 5 |
| 6 | `handby init`: answer the questions | 3 |
| 7 | `handby pair`: scan the QR code with the phone | 2 |
| 8 | Unmute and ask "what time is it?" | 1 |
| | **Total** | **≈ 28** |

### 1. A coding agent

Handby works with **Claude** (Claude Code, a Claude Pro or Max account) **or ChatGPT** (OpenAI's Codex CLI, your
ChatGPT account). You don't have to install either first: the installer looks at what is on the computer.

- Several installed: it lists them and you pick one (Enter = the first).
- One installed: it uses that one and says which.
- None: it asks `1) Claude (Claude Code)  2) ChatGPT (Codex)` (Enter = Claude) and installs it with the vendor's
  own method: Claude Code with Anthropic's installer (no admin), Codex with `npm install -g @openai/codex` (it asks
  before installing Node.js LTS with winget if Node.js is missing).

Then a browser window opens for the sign-in (`claude auth login` / `codex login`). `-Agent claude` or
`-Agent codex` answers the question in advance. To switch later: `handby init --agent codex` (or the setup page).

- Claude Code and Codex CLI are the tested agents (verified on the developer's PC: Claude Code 2.1.329, codex-cli
  0.167.0). Gemini CLI, Aider and OpenCode are experimental. See [agents.md](agents.md).

### 2. The network

- **Tailscale (suggested):** works from anywhere. Install Tailscale on the PC and the iPhone and log in to the
  same tailnet. In the admin console, turn on MagicDNS and HTTPS certificates (sourced: tailscale.com docs,
  "Tailscale Serve requires you to enable HTTPS certificates in your tailnet").
- **Home LAN:** nothing to install, but it only works while the phone is on the same network as the PC. A DHCP
  reservation for the PC on your router saves re-pairing when its address changes.

The trade-offs are in [network.md](network.md).

### 3. Deepgram key

Create an account at deepgram.com and make an API key in its console. New accounts get $200 of free credit
(sourced: deepgram.com pricing). `handby init` asks for the key with a hidden prompt and stores it in
`~/.handby/.env`, readable only by your user.

### 4. The iPhone app

Open the TestFlight link you were given, install TestFlight, then the app. Allow the microphone. In LAN mode,
allow "Local Network" when iOS asks; without it the app cannot reach your PC.

### 5. The installer

Download the release zip and its `SHA256SUMS`, check the hash (`Get-FileHash handby-v*.zip`), and extract it.
Then double-click **Install Handby.cmd** in the extracted folder (Windows may ask "Do you want to run this
file?": click **Run**; the file is not signed yet). It runs `install.ps1` from that folder in a console window,
for your user only. At the end it starts Handby and opens the **setup page** in your browser: point the iPhone
Camera at the big code. Open the page again later with `handby pair` (or `http://127.0.0.1:8787/setup`, this
PC only). `-NoOpen` skips the page.

The same by hand: `install.ps1` must be run from **inside the extracted folder** (it takes the program from
there). **Read it**, then run it in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

It installs Python 3.13 via winget if missing (it asks first), puts the package in `%LOCALAPPDATA%`, creates a
virtual environment, downloads livekit-server and the Kokoro voice models at pinned versions and checks their
SHA-256, and in LAN mode adds Windows Firewall rules for the Private profile only (admin, asks first). It
contacts only GitHub, the Python/winget sources and the model download host (inferred: the allow-list is enforced
by a test).

**Herdr (recommended).** The installer offers Herdr, a desktop app for terminals and coding agents that keep
running, with its `hc` runtime. Say yes and it downloads Herdr app 0.1.18 and herdr-core 0.1.22 from
releases.herdr.dev at pinned versions, checks their SHA-256 and Herdr's code signature, and puts them where
Herdr's own installer would (`%LOCALAPPDATA%\Programs\herdr-app` and `herdr-core`, Start menu, your PATH; no
admin). A part that is already there is left alone, and Herdr updates itself after that. The pin is "pinned on
first sight": the hashes matched Herdr's own list on 2026-11-28. If anything fails, the install goes on and prints
how to install Herdr yourself (https://herdr.dev/download/). `-NoHerdr` skips the question. Handby keeps the agent
you picked; Herdr is not switched on as Handby's agent.

**Admin installs (opt-in).** A clean install asks "Also let the agent install apps for all users…?" (same
admin prompt as the safety helper); `install.ps1 -AdminInstall` answers yes, and `-Yes` leaves it off. It sets up the install service, so
your agent can install one MSI or winget package per Face ID yes on the phone (see
[approvals](approvals.md#admin-installs-windows-opt-in-installer--admininstall)). It trusts no phone yet: afterwards
run `handby admin pair` at this PC (one more admin prompt, scan, type yes). That is your pairing too, so skip the
code in the window. The setup page's **Allow computer control** step checks the safety helper and the install
service live and shows that command. Already installed? Run the installer again with `-AdminInstall`
(it reinstalls the safety helper and keeps your settings). To turn admin installs off, run the installer again
without `-AdminInstall`: it stops and removes the install service (its audit log stays).

**Without questions (scripts, agents).** Any argument `install.ps1` doesn't know goes to `handby init`, so
this installs with no prompts:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 --non-interactive --name Ana --agent claude --network tailscale --host 100.x.y.z
```

`--non-interactive` never asks for the Deepgram key: add it afterwards (see step 6).

**Ports.** Handby uses TCP 7880 (LiveKit), 8787 (local speak/show, on 127.0.0.1 only) and 8788 (pairing and
tokens), plus UDP 50000-50100 for the call audio. All of them must be free. If another program holds them
(for example a second voice stack), pick others with `--ports LIVEKIT,SPEAK,TOKEN`, either on `install.ps1` or
later with `handby init --ports 22880,28787,28788`. The UDP range moves with the LiveKit port:
it starts at 50000 + (LiveKit port - 7880) and is 100 ports wide, so `--ports 22880,...` uses UDP 65000-65100.
A LiveKit port below 7880 or above 22880 falls back to 50000-50100. `handby doctor` says if a port is taken.

### 6. `handby init`

Asks for your name, your agent, the network mode and address, and the Deepgram key. It writes
`~/.handby/config.json`, generates this install's own LiveKit keys, creates the LAN certificate if needed, and
writes the voice rules into your agent's instruction file (`CLAUDE.md`, `AGENTS.md`, ...) inside a marked block,
keeping your own text. Re-running it never overwrites your secrets.

**Adding or changing the Deepgram key later** (for example after a `--non-interactive` install): run
`handby init` again in a terminal. It asks the same questions with your current answers as defaults (press
Enter to keep each one), then asks for the key with a hidden prompt. Or put `DEEPGRAM_API_KEY=...` on its own
line in `~/.handby/.env`. Then restart Handby so the relay reads the key: sign out of Windows and back in (the
"Handby" logon task starts it again). On a Mac, see [install-mac.md](install-mac.md).

### 7. `handby pair`

Opens the setup page in your browser: a big QR code for the iPhone Camera, plus status (Tailscale, agent,
phone, last heard) and a "Show a new code" button. The code is single use and valid for 10 minutes.
`handby pair --terminal` prints the QR in the terminal instead (also used when no browser can open).

### 8. Talk

Unmute in the app and ask "what time is it?". The agent answers by voice. If something fails, run
`handby doctor`: one line per check, `OK` or `FIX: ...`.

## What it costs you per month

| Item | Cost | Label |
|---|---|---|
| Claude Code: Claude Pro $20, Max 5x $100, Max 20x $200 | $20–200 | sourced (support.claude.com) |
| Codex CLI: included with ChatGPT plans, or a pay-per-token API key | $20–200, or API usage | inferred (not re-checked) |
| Gemini CLI: free tier with a Google login; paid tiers or API key for more | $0+ | inferred |
| Aider / OpenCode: free software; you pay your model provider, or run local models | $0 + API usage | inferred |
| Deepgram Nova-3 streaming, about 60 minutes unmuted per day (≈ 1,800 min/month) at $0.0048–0.0077/min | ≈ $9–14 | price sourced (deepgram.com); usage inferred |
| Muted time: Deepgram bills "per second of processed audio", not silence | ≈ $0 | sourced (deepgram.com pricing FAQ); not measured |
| Text-to-speech (local Kokoro), LiveKit (runs on your PC) | $0 | verified |
| Tailscale Personal (up to 6 users, non-commercial) or your LAN | $0 | sourced (tailscale.com pricing) |
| **Total** | **≈ $9** (free agent tier, light use) **to ≈ $215+** (top agent plan, heavy use) | inferred |

## Uninstall

`handby uninstall` stops Handby and removes the logon task, the PATH entry, the Desktop icon and the voice
rules block from your agent's rules file (your own text in that file stays). It keeps `~/.handby/`
(pairing, keys, voice models); `handby uninstall --purge` deletes that too. It then prints the two things
left for you: the firewall rules (LAN mode; one admin command, printed) and the program folder to delete
(`%LOCALAPPDATA%\Handby` by default).

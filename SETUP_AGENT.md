# Set up Handby on this computer (for a coding agent)

You are a coding agent (Claude Code, Codex, …) and a person asked you to set up Handby from this repo.
Handby is only the voice line: the person talks on their iPhone, and a coding agent on this computer
does the work and answers by voice. It installs no agent framework, memory or tools. The agent the phone
talks to is the person's own.

Work through the steps in order. Run the check after each step. If a check fails, stop and tell the person
what failed. Lines marked **PERSON** are things only the person can do. Ask them, then wait.

Never ask the person to paste a secret (the Deepgram key) into this chat. Step 5 gives them a place to
type it that does not go through you.

## 0. Facts to collect first (ask in one message)

1. Which AI should answer the phone: `claude` (Claude, via Claude Code) or `codex` (ChatGPT, via OpenAI's
   Codex CLI); both verified. `gemini` / `aider` / `opencode` are experimental. Claude Code and Codex need not
   be installed yet: the installer installs the chosen one with its vendor's method (Codex: `npm install -g
   @openai/codex`, Node.js LTS first if missing) and runs its sign-in (`claude auth login` / `codex login`,
   a browser sign-in: **PERSON**). Check with `claude auth status` / `codex login status` (exit 0 = signed in).
2. Which folder that agent should work in. The voice rules get written into that folder's `CLAUDE.md` /
   `AGENTS.md`, between markers, and the rest of the file is kept. Default: `~/.handby/agent`.
3. Network: **tailscale** (works away from home; Tailscale must be installed and logged in on the computer
   and the phone) or **lan** (same Wi-Fi only; Windows asks once for admin rights to add firewall rules).
   If `tailscale ip -4` prints an address, suggest tailscale. Otherwise suggest lan.
4. What the agent should call them (it goes in the voice rules; default "you").

## 1. Requirements check

- Windows 10/11 (x64), or a Mac with Apple Silicon on macOS 15 or newer.
- Python 3.12–3.14. The installer finds it, or installs 3.13 for this user only (winget on Windows;
  Homebrew or python.org on a Mac, which needs the person's password: **PERSON**).
- About 1 GB of free disk space (voice models about 340 MB, plus the Python packages).

## 2. Install (run it in the background: it downloads ~400 MB and can take 5–15 minutes)

Run it from the root of this repo. `<name>`, `<agent>`, `<folder>` and `<mode>` are the answers from step 0.

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Yes -NoOpen --non-interactive --name "<name>" --agent <agent> --agent-dir "<folder>" --network <mode>
```

Mac:

```bash
bash install.sh --yes --no-open --non-interactive --name "<name>" --agent <agent> --agent-dir "<folder>" --network <mode>
```

- `-Yes` / `--yes` answers the installer's own questions. On Windows one admin (UAC) prompt still appears: it
  installs the **safety helper** (a service that keeps the phone key, Stop and the card away from the agent) and
  its firewall rules. **PERSON**: tell them to click Yes. You can't click it for them, and don't try to get round
  it. If they decline, Handby still works in "not isolated" mode and says so; running the installer again adds
  the helper. Without the helper, **lan** mode asks once more for the firewall rules (`-NoFirewall` skips them;
  the phone then can't reach the computer). `-NoHelper` skips the helper (developers only).
- On a Mac the helper comes only with the .pkg (it asks for the password once). `install.sh` alone leaves it out.
- Tailscale mode stops with `no host` if Tailscale is not logged in. **PERSON**: install Tailscale from
  tailscale.com and log in on this computer, then run the installer again.
- Every download is checked against a pinned SHA-256. A mismatch stops the install before anything is
  installed. Report that; don't work around it.

The CLI is not on PATH in your current shell yet. Use the full path from now on:

- Windows: `%USERPROFILE%\.handby\bin\handby.cmd`
- Mac: `~/.handby/bin/handby`

Below, `handby` means that path.

**Check:** the installer exited 0, and `handby status --json` prints JSON.

## 3. Start it

```
handby up
```

**Check:** `handby status --json` shows `"running": true`. (`up` returns immediately if it is already
running. On a Mac the installer has already started it.)

## 4. Doctor

```
handby doctor --json
```

It prints `{"ok": bool, "checks": [{"ok": bool, "msg": str}]}` and exits 0 when everything is OK.
Every failed check's `msg` says how to fix it. At this point `DEEPGRAM_API_KEY` is expected to be
missing (step 5). Fix anything else first.

## 5. Deepgram key (speech-to-text): **PERSON**

1. **PERSON:** create a free account at console.deepgram.com and create an API key.
2. **PERSON:** paste it into the Deepgram field on the setup page at `http://127.0.0.1:<speak port>/setup`.
   `handby status --json` prints this address as `setup_url`. Open it for them with `handby pair`, which
   opens the same page. Or they can run `handby key` in their own terminal (hidden input).
   Saving restarts the relay by itself.

**Check:** `handby doctor --json` → `"ok": true`. If the key was written to the file some other way, run
`handby restart`.

## 6. Phone

1. **PERSON:** install the iPhone app (iOS 18+) from the TestFlight link:
   https://testflight.apple.com/join/CKz3XVqD (TestFlight first, then the link).
2. Tell the person the setup page address (`setup_url` from `handby status --json`), then run
   `handby pair --wait-paired 600`. It opens the setup page with a one-time QR code and waits up to 10
   minutes for the phone to scan it. Exit 3 means the page never loaded in a browser within a minute, so
   there was nothing to scan. Ask the person to open the address themselves, then run it again.
3. **PERSON:** scan the code with the iPhone **Camera** app, tap the banner, then allow the microphone and
   local network access. In tailscale mode, the phone's Tailscale must be logged in to the same tailnet.

**Check:** the command prints `phone paired` and exits 0. Then `handby status --json` shows `"paired": true`.
Once the app is open, it also shows `"connected": true`.

## 7. Say hello

**PERSON:** tap the mic in the app and say "hello". The agent's answer is spoken on the phone. If nothing
comes back, run `handby doctor` again and read `~/.handby/relay.log`.

## Done: tell the person

- How to stop it: the red Stop button in the app, or say "stop stop stop".
- Voice access is their agent's access to this computer (see Security in README.md).
- The setup page (`handby pair` opens it) manages phones, the agent and permissions.

## Command reference

| Command | What it does | Exit codes |
|---|---|---|
| `handby status [--json]` | running / paired / connected, agent, network, setup page URL | 0 running, 2 not running |
| `handby doctor [--json]` | every check, each with its fix | 0 all OK, 1 something to fix |
| `handby up` / `handby restart` | start / restart (restart reloads config and keys) | 0 ok, 2 did not start |
| `handby pair [--wait-paired S]` | the setup page with a one-time QR code; optionally waits for the phone | 0 ok, 1 no phone in S s, 2 relay down, 3 page never loaded |
| `handby init --non-interactive …` | change the agent, folder, network or ports (`handby init --help`) | 0 ok, 1 bad input |
| `handby devices` / `handby revoke <id>` | list / unpair the phone | |
| `handby uninstall [--purge]` | remove it for this user (`--purge` also deletes `~/.handby`) | 0 |

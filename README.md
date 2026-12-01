<p align="center"><img src="docs/handby-logo.png" alt="Handby logo: a glowing orange orb" width="160" height="160"></p>

<h1 align="center">Handby</h1>

<p align="center"><strong>Talk to your coding agent from your iPhone.</strong></p>

<p align="center"><a href="https://handby.pages.dev">Website</a> · <a href="#install">Install</a> · <a href="#security-in-short">Security</a> · <a href="https://github.com/Peeyushmeher/handby/issues">Help</a></p>

<table align="center">
<tr>
<td align="center"><h3><a href="https://github.com/Peeyushmeher/handby/releases/download/v0.1.9/handby-v0.1.9.zip">Download for Windows</a></h3><sub>handby-v0.1.9.zip · unzip, double-click <b>Install Handby</b></sub><br><sub>SHA-256 <code>8e1bbd50da443e43ad59a472d95ac11448eea7fcc5549209070062be912cb04c</code></sub></td>
<td align="center"><h3><a href="https://github.com/Peeyushmeher/handby/releases/download/v0.1.9/Handby-0.1.9.pkg">Download for Mac</a></h3><sub>Handby-0.1.9.pkg · notarized installer</sub><br><sub>SHA-256 <code>56138f2a8d38f73c591131ce2c877bfd4d5f85c991f32634c077f82390c553c4</code></sub></td>
</tr>
</table>


Handby is the voice line between your iPhone and the coding agent on your own Windows PC or Mac. You talk on
your phone. The agent you already use, like Claude Code or Codex, does the work on your computer and answers
out loud. Step away from the desk and keep your agent working: from the couch, the kitchen, or anywhere with
Tailscale.

<table>
<tr>
<td align="center" width="50%"><img src="docs/screen-phone.png" alt="The Handby talk screen on an iPhone: the orange orb, the word Listening, the agent's last reply, and the Mute, Pause voice and Stop agent buttons" width="300"><br><sub>On your iPhone (illustration of the app's talk screen)</sub></td>
<td align="center" width="50%"><img src="docs/screen-computer.png" alt="The Handby window on the computer: the orb, Live on your iPhone, the last reply, and the Stop agent button" width="380"><br><sub>On your computer while the phone is live</sub></td>
</tr>
</table>

## What it does

- **Your agent does the work.** Handby is only the line. Claude Code and Codex CLI are tested; Gemini CLI, Aider
  and opencode work as experimental presets, or bring your own command.
- **Answers out loud.** Replies are spoken by a voice that runs on your computer. Speech-to-text runs on your
  computer too; a free Deepgram key is optional and makes it faster.
- **Files to your phone.** The agent can send files, pictures and notes to your iPhone, and you can send photos and
  files to it.
- **You stay in control.** The red Stop button, or saying "stop stop stop", halts the running turn and drops
  anything queued. Mute and pause from the Lock Screen.
- **No server in the middle.** Audio, pairing and files travel only between your phone and your computer, over
  Tailscale or your home Wi-Fi. No server run by the developer, no telemetry, no update check.
- **Set up in about 10 minutes.** One line on the computer, one QR code to scan with the iPhone Camera.

Handby 0.1.8 is pre-release software. It is free and open source (Apache-2.0).

## Before you start

- **A computer:** Windows 10 or 11 (x64), or a Mac with Apple Silicon (M1 or newer) on macOS 15 or newer.
  Intel Macs are not supported.
- **An iPhone** on iOS 18 or newer.
- **A coding agent, installed and logged in** on the computer: Claude Code or Codex CLI (tested), or Gemini CLI,
  Aider or opencode (experimental). `claude --version` or `codex --version` must print a version.
- **Tailscale** (free for personal use, works away from home), with the **same Tailscale account on the computer
  and the phone**. On Windows the installer installs it if it is missing; on a Mac, install it and sign in first.
  Or use your home Wi-Fi, on a trusted home network only.
- **About 1 GB of free disk.** The install downloads about 400 MB and takes 5 to 15 minutes.
- **Windows:** one admin (UAC) prompt near the end installs the safety helper (see [Security](#security-in-short)).
  Click Yes. If you decline, Handby still works and the setup page says "safety helper: not isolated".
- **Mac:** the Mac installer asks for your Mac password and includes the safety helper. Testers have run the Mac
  install end to end; a voice call on a real Mac has not been confirmed in testing yet.

Optional: a free [Deepgram](https://console.deepgram.com) key makes speech-to-text faster. Without it,
speech-to-text runs on your computer.

**Tip:** install Tailscale and TestFlight on the iPhone first ([step 3](#3-pair-your-iphone)). The pairing code
works for 10 minutes.

## Install

### 1. Download and install

**Windows:** [Download for Windows](https://github.com/Peeyushmeher/handby/releases/download/v0.1.9/handby-v0.1.9.zip) (handby-v0.1.9.zip, SHA-256 `8e1bbd50da443e43ad59a472d95ac11448eea7fcc5549209070062be912cb04c`).

1. Unzip it, open the folder and double-click **Install Handby** (Install Handby.cmd). It is not signed yet, so
   Windows may ask "Do you want to run this file?": click **Run**.
2. A console window installs Handby for your user. It installs Tailscale if it is missing and opens the Tailscale
   login.
3. Near the end, one admin (UAC) prompt adds the safety helper: click **Yes**.

**Mac:** [Download for Mac](https://github.com/Peeyushmeher/handby/releases/download/v0.1.9/Handby-0.1.9.pkg) (Handby-0.1.9.pkg, notarized, SHA-256 `56138f2a8d38f73c591131ce2c877bfd4d5f85c991f32634c077f82390c553c4`).

1. **First**, install [Tailscale](https://tailscale.com/download/mac) and sign in, so it says Connected. The
   installer stops and asks for it otherwise.
2. Double-click **Handby-0.1.9.pkg**, click **Continue**, then **Install**, and enter your Mac password.
3. It installs Handby and the safety helper, starts Handby and opens the setup page.

To check a download first: `Get-FileHash "$HOME\Downloads\handby-v0.1.9.zip"` (Windows) or
`shasum -a 256 ~/Downloads/Handby-0.1.9.pkg` (Mac) must show the SHA-256 above.

### Advanced: install from a terminal, or let your agent do it

**One line.** It downloads the same Handby 0.1.8 zip, checks its SHA-256 against `HANDBY_SHA256` and refuses to
install if they differ, installs Handby with the defaults (your name from the computer's account, the agent it
finds, Tailscale) and opens the Tailscale login.

Windows, in PowerShell (not as admin):

```powershell
$env:HANDBY_RELEASE_URL = 'https://github.com/Peeyushmeher/handby/releases/download/v0.1.9'
$env:HANDBY_SHA256 = '8e1bbd50da443e43ad59a472d95ac11448eea7fcc5549209070062be912cb04c'
irm "$env:HANDBY_RELEASE_URL/get.ps1" | iex
```

Mac, in Terminal:

```sh
export HANDBY_RELEASE_URL=https://github.com/Peeyushmeher/handby/releases/download/v0.1.9
export HANDBY_SHA256=8e1bbd50da443e43ad59a472d95ac11448eea7fcc5549209070062be912cb04c
curl -fsSL "$HANDBY_RELEASE_URL/get.sh" | sh
```

On a Mac without Homebrew, it opens Tailscale's download page instead of installing Tailscale.

On a Mac this way has no safety helper (the setup page says "not isolated"); use the Mac installer for that.

**Let your agent do it.** Paste this into Claude Code or Codex on the computer:

> Clone https://github.com/Peeyushmeher/handby and follow its SETUP_AGENT.md to set up Handby on this computer.

It asks a few things first (which agent, which folder it works in, Tailscale or home Wi-Fi), runs the installer
and stops for what only you can do. If it asks for a Deepgram key, you can skip it. Never paste a key into the
chat; the setup page has a field for it.

### 2. Log in to Tailscale

On Windows (and with the one line), a browser window opens with the Tailscale login. On a Mac you signed in to
Tailscale before installing. Use the account you will also use on your iPhone.

When the install finishes, the **setup page** opens in your browser with a QR code. Open it again any time with
the **Handby** icon on your Desktop, with `handby pair`, or at `http://127.0.0.1:8787/setup` (on that computer
only). Handby starts by itself each time you log in to the computer.

### 3. Pair your iPhone

1. **Tailscale:** install the Tailscale app and log in with the same account as the computer.
2. **The Handby app:** install Apple's **TestFlight** app, then open the public beta link and install
   **Handby Voice**: https://testflight.apple.com/join/CKz3XVqD
3. **Pair:** point the iPhone **Camera** at the QR code on the setup page and tap the banner. Allow the microphone,
   and Local Network if iOS asks. Code expired? Click **Show a new code** on the setup page.

### 4. Say hello

Tap the mic in the app and say "hello". Your agent's answer is spoken on the phone.
To stop it at any time: the red **Stop** button in the app, or say "stop stop stop".

## If something is off

- Run `handby doctor`. Every failed check says how to fix it. If `handby` is not found, use the full path:
  `%USERPROFILE%\.handby\bin\handby.cmd` (Windows) or `~/.handby/bin/handby` (Mac).
- Nothing comes back when you talk: read the log at `~/.handby/relay.log`, and check that your agent works on
  its own in a terminal.
- The phone can't reach the computer: both must be logged in to the same Tailscale account, with Tailscale on.
  On home Wi-Fi, allow **Local Network** for the app in iPhone Settings.
- A Mac with its lid closed on battery goes to sleep and drops the call.
- Lost phone: `handby devices`, then `handby revoke <device id>`, or Remove on the setup page.
- Uninstall: double-click **Uninstall Handby.cmd** / **Uninstall Handby.command**, or run `handby uninstall`
  (`--purge` also deletes `~/.handby`).

More: the [Get started page](https://handby.pages.dev/get-started/), [docs/install.md](docs/install.md)
(Windows), [docs/install-mac.md](docs/install-mac.md) (Mac), [docs/network.md](docs/network.md)
(Tailscale or Wi-Fi), [docs/agents.md](docs/agents.md), [docs/privacy.md](docs/privacy.md).

## Security in short

- **Voice access is your agent's access to your computer.** Whatever your agent may do, like reading files,
  running commands or pushing code, anyone who can talk through your paired phone can ask it to do. Handby runs
  your agent with its permission prompts off (for example Claude Code with `--dangerously-skip-permissions`).
- **Prompt injection:** links, pages and files you send from the phone can contain someone else's instructions.
  Your agent is told to treat them as data, but no agent follows that perfectly.
- **Pairing** uses a one-time QR code (valid 10 minutes); the computer keeps only a hash of the phone's secret.
  One phone at a time.
- **Home Wi-Fi mode is for a trusted network only.** On shared Wi-Fi, use Tailscale.
- **Face ID is not a wall against a hijacked agent.** Without the safety helper, approvals, Stop and the limits
  live on your computer as your user, like the agent. A determined hijacked agent can still get round all of it.
  The **safety helper** (added by the Windows installer and the Mac installer) keeps the phone's key, Stop and the
  approval settings where the agent can't change them.

Read the full notes before you pair a phone: [Security on the website](https://handby.pages.dev/faq/#security).
Details: [docs/approvals.md](docs/approvals.md), [docs/network.md](docs/network.md).

## Status

Pre-release. Still to come: a signed Windows installer, a Mac
menu-bar and Windows tray app, the approval card in the iPhone app, and Android. The iPhone app is in a public
TestFlight beta.

## Help

Questions, bugs and ideas: [GitHub issues](https://github.com/Peeyushmeher/handby/issues). Include the output of
`handby doctor`, and never paste keys.

## License

Apache-2.0, see [LICENSE](LICENSE). Coding agents are not bundled: each is its vendor's software under its own
terms. Third-party components and their licences: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Working on the code? See [docs/DEVELOPING.md](docs/DEVELOPING.md).

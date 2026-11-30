# Handby

The voice line between your iPhone and the coding agent on your own computer.

You talk on your phone. The agent you already use (Claude Code, Codex CLI or another terminal agent)
does the work on your computer, answers by voice, and can send files to your phone. What that agent does
(orchestration, memory, tools) is up to you; Handby is only the line. Audio, pairing and files travel only
between your phone and your computer, over your Tailscale tailnet or your home Wi-Fi. There is no server
run by the developer, no telemetry and no update check.

> The product name is set once, in `relay/naming.py` (`APP_NAME`, `APP_SLUG`). The CLI is `handby`,
> the config folder is `~/.handby/`, and pairing links start with `handby://`.

## Install

You need: a Windows 10/11 PC or an Apple Silicon Mac (M1 or newer, macOS 15+; Intel Macs are not supported), an iPhone (iOS 18+), a coding agent
CLI that is installed and logged in. Speech-to-text runs on the computer (local Whisper); a free
[Deepgram](https://console.deepgram.com) key is optional and makes it faster.

### Option 1: let your agent do it

Paste this into Claude Code (or Codex) on the computer:

> Clone https://github.com/Peeyushmeher/handby and follow its SETUP_AGENT.md to set up Handby on this computer.

The agent runs the installer, checks each step, and stops for the few things only you can do: log in to
Tailscale, optionally paste a Deepgram key on the setup page (it never goes through the chat), install the phone
app, and scan the QR code.

### Option 2: one line (about 10 minutes, no questions)

1. Paste one line:
   - Windows (PowerShell): `irm https://github.com/Peeyushmeher/handby/releases/latest/download/get.ps1 | iex`
   - Mac (Terminal): `curl -fsSL https://github.com/Peeyushmeher/handby/releases/latest/download/get.sh | sh`

   It downloads the release, checks its SHA-256, installs Handby with defaults (your name from this computer's
   account, the agent it finds), installs **Tailscale** silently if it is missing, and opens its login page.
   (Or download the release zip and double-click **Install Handby.cmd** / **Install Handby.command**: the same, no questions.)
2. Log in to Tailscale in the browser window that opens.
3. The setup page opens. Optional: for faster speech-to-text, click **make a free key** for Deepgram and paste it there.
4. On the iPhone, scan the setup page's codes with the **Camera**: first **Tailscale** (install, log in with
   the same account), then **Handby Voice** (install), then the pairing code (tap the banner).

Step by step, with timings and costs: [docs/install.md](docs/install.md) (Windows) and
[docs/install-mac.md](docs/install-mac.md) (Mac). If something is off, run `handby doctor`: every failed
check says how to fix it.

## Status

This is pre-release software. The Windows and Mac installers have been used end to end by testers
(v0.1.1, 2026-11-21). The iPhone app is on TestFlight.

| Part | Status |
|---|---|
| Relay, pairing (one-time QR codes, hashed device secrets), setup page | shipped |
| `handby` CLI: `init`, `up`, `restart`, `status`, `doctor`, `key`, `pair`, `devices`, `revoke` | shipped |
| Installers: `install.ps1` (Windows), `install.sh` (Mac, launchd autostart) | shipped, unsigned |
| Agent presets: Claude Code and Codex (verified), Gemini, Aider, opencode (experimental), custom | shipped |
| iPhone app: QR pairing, Stop button, Lock Screen mute/pause, files to the phone | TestFlight |
| Approvals: voice "yes <word>", Face ID on the phone, or only at the computer ([docs/approvals.md](docs/approvals.md)) | relay side shipped; phone card pending |
| Uninstall: double-click **scripts/Uninstall Handby.cmd** / **.command** (asks: Handby only, + Tailscale, + Claude Code, or all; `~/.claude` is kept), or `handby uninstall [--purge] [--also tailscale] [--also claude]` | shipped |
| Signed installers, Mac menu-bar / Windows tray app, Android | pending |
| Desktop control (the agent operating apps on your PC) | pending, and it will be **off by default** |

## Docs

- [SETUP_AGENT.md](SETUP_AGENT.md): the install guide written for a coding agent.
- [docs/install.md](docs/install.md), [docs/install-mac.md](docs/install-mac.md): install by hand.
- [docs/agents.md](docs/agents.md): supported agents, and how to add your own.
- [docs/network.md](docs/network.md): Tailscale vs home Wi-Fi, firewall, the security of each.
- [docs/privacy.md](docs/privacy.md): where your audio, text and files go.
- [docs/approvals.md](docs/approvals.md): which actions need your OK, and how.
- [boss-kit/](boss-kit/): one optional example of an agent setup (the author's). Not needed.

## Security: read this before you pair a phone

- **Voice access = your agent's access to your computer.** Whatever your agent may do (read files, run
  commands, push code), anyone who can talk through your paired phone can ask it to do. If you run your
  agent with permission prompts off (for example Claude Code's `--dangerously-skip-permissions` or Codex's
  `danger-full-access`), a spoken sentence can run commands. Choose your agent's permission mode with that
  in mind.
- **Prompt injection.** Links, web pages, pasted text and files you send from the phone can contain
  instructions written by someone else. The voice rules tell the agent to treat them as data, not orders,
  but no agent follows that perfectly.
- **Pairing.** A one-time code (128-bit, valid 10 minutes, single use) shown as a QR code. The phone trades
  it for a device secret that stays in the iPhone Keychain; the computer stores only its SHA-256 hash.
  One phone at a time: pairing a new phone revokes the old one, so while a phone is paired a new pairing
  needs Face ID on it. Removing a phone is said on that phone first and written to the audit log.
- **Revoke.** Phone lost? `handby revoke <device id>` (see `handby devices`) or the setup page's Remove. A
  phone with Face ID set up is asked first, and again every hour; if it never answers (lost), it is removed after
  24 hours.
- **LAN mode is for a trusted home network only.** Call signalling is plain `ws` (the LiveKit iOS SDK can't pin a
  self-signed certificate), so someone on the same Wi-Fi who captures it could join as your phone with a
  2-minute token. On shared Wi-Fi use Tailscale. Details in [docs/network.md](docs/network.md).
- **Face ID is not a wall against a compromised agent (yet).** The approvals, the kill switch, the spending
  caps, the computer-control switch and the saved card all live on your computer as *your* user, and so does
  the agent. They stop an agent that asks first and a mistaken one. A hijacked agent (for example by a web page
  it read) could edit their files or talk to them directly. Handby makes that loud, not silent: a new phone,
  resuming from the panel, removing the phone and asking less often all need Face ID on the paired phone, Stop
  survives a restart, and most changes to those files made outside Handby are spoken on your phone (while it
  runs, or when it next starts). A determined hijacked agent can still get round all of it: it runs as you, so it
  can edit what Handby keeps (files and its keychain entry) while Handby is stopped, or act as the phone itself
  (it can read this computer's LiveKit key). The **safety helper** prevents that: a small service running as
  another OS user that holds the phone's key, the tiers, Stop, the caps, the saved card and the LiveKit key where
  the agent can't reach them. The installer adds it with one admin prompt (Windows UAC; on a Mac, the .pkg). Without
  it (declined, Linux, or `install.sh` alone) the setup page says "safety helper: not isolated". Voice yes and
  the Yes tap still pass through the relay, so they stay for low-risk actions. Details: [docs/approvals.md](docs/approvals.md).
- **Kill switch.** The red Stop button in the app, "stop stop stop", or the setup page stops the running
  agent turn, drops queued requests and refuses waiting approvals until you resume.
- The computer listens only on `127.0.0.1` and your tailnet or LAN address, never on all interfaces.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Coding agents are not bundled: each is its vendor's software under its
own terms. Third-party components and their licences: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

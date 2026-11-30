# Developing Handby

Notes for people (and coding agents) working on the code. To install Handby, see the [README](../README.md).

## Layout

- `relay/`: the computer side (aiohttp relay, LiveKit, pairing, the setup page `relay/panel.html`).
- `bin/handby.py`: the `handby` CLI.
- `ios/`: the iPhone app (SwiftUI, built in CI).
- `templates/voice-rules.md`: the rules written into the user's agent folder.
- `install.ps1` / `install.sh`: the installers; `get.ps1` / `get.sh`: the one-line installers.
- `boss-kit/`: one optional example of an agent setup. Not needed.

## Scope

Handby is only the voice layer between the phone and the user's own agent. Don't add orchestration, memory or
tool stacks to the core.

## Naming

The product name is set once, in `relay/naming.py` (`APP_NAME`, `APP_SLUG`). Code must import it, never repeat
it. The installers repeat it once at the top, and a test checks that they match. The CLI is `handby`, the config
folder is `~/.handby/`, and pairing links start with `handby://`.

## Tests

```
python -m pytest tests
```

The unit tests need no network, phone or real ports.

## Secrets

`~/.handby/.env`, `.env.livekit`, `devices.json` and `tls/key.pem` are written owner-only and never printed.
Keep it that way.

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
| Approvals: voice "yes <word>", Face ID on the phone, or only at the computer ([docs/approvals.md](approvals.md)) | relay side shipped; phone card pending |
| Uninstall: double-click **scripts/Uninstall Handby.cmd** / **.command** (asks: Handby only, + Tailscale, + Claude Code, or all; `~/.claude` is kept), or `handby uninstall [--purge] [--also tailscale] [--also claude]` | shipped |
| Signed installers, Mac menu-bar / Windows tray app, Android | pending |
| Desktop control (the agent operating apps on your PC) | pending, and it will be **off by default** |

## Docs

- [SETUP_AGENT.md](../SETUP_AGENT.md): the install guide written for a coding agent.
- [install.md](install.md), [install-mac.md](install-mac.md): install by hand, with timings and costs.
- [agents.md](agents.md): supported agents, and how to add your own.
- [network.md](network.md): Tailscale vs home Wi-Fi, firewall, the security of each.
- [privacy.md](privacy.md): where your audio, text and files go.
- [approvals.md](approvals.md): which actions need your OK, and how.

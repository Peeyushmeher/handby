# Notes for coding agents

**Asked to set up Handby on this computer?** Follow [SETUP_AGENT.md](SETUP_AGENT.md) step by step. Don't
improvise an install from the source.

## Working on the code

- Layout: `relay/` the PC side (aiohttp relay, LiveKit, pairing, setup page `relay/panel.html`),
  `bin/handby.py` the CLI, `ios/` the iPhone app (SwiftUI, built in CI), `templates/voice-rules.md` the
  rules written into the user's agent folder, `install.ps1` / `install.sh` the installers.
- Scope: Handby is only the voice layer between the phone and the user's own agent. Don't add
  orchestration, memory or tool stacks to the core. `boss-kit/` is one optional example setup.
- The product name lives in `relay/naming.py` (`APP_NAME`, `APP_SLUG`). Code must import it, never
  repeat it. The installers repeat it once at the top, and a test checks that they match.
- Tests: `python -m pytest tests` (the unit tests need no network, phone or real ports).
- Secrets (`~/.handby/.env`, `.env.livekit`, `devices.json`, `tls/key.pem`) are written owner-only and
  never printed. Keep it that way.

# Privacy

**Short version:** your voice, your text and your files go to your PC, to your speech-to-text account (if you
added one) and to your agent vendor. No analytics, no crash reporting from the PC, no update check. Two features
send data to someone else, and only when you use them: **Phone calls** go through a calls service run by whoever
invited you (and their phone provider), and **Feedback** in the app sends a report the way you choose.

Labels: **verified** = checked in this code. **sourced** = from the vendor's own page. **inferred** = design
intent or reasoning that has not been tested end to end yet.

## Where each kind of data goes

| Data | Goes to | Label |
|---|---|---|
| Your microphone audio | your PC only, over your tailnet or LAN (WebRTC, encrypted with DTLS-SRTP) | design verified in code; encryption inferred from the WebRTC standard |
| The same audio, for speech-to-text | your own Deepgram account, from your PC (`api.deepgram.com`), with your key | verified (the relay calls Deepgram directly) |
| The same audio, with no Deepgram key (or when Deepgram fails) | nowhere: local Whisper on your PC transcribes it. Its model (~460 MB) downloads once from Hugging Face (`huggingface.co`) | verified (tests/test_local_stt.py) |
| Your PC microphone, when you talk in the desktop window (`pc_voice`, off by default) | the same as phone audio: to your own Deepgram account from your PC if you set a key, else local Whisper on your PC. It never goes through the phone or LiveKit, and the mic is only on after you press the mic button in that window | verified in code (`relay/main.py` `/voice/ws`); tests/test_pc_voice.py |
| Switch prompt (`pc_voice_suggest`, off by default) | nowhere: the PC reads how long since its own last keyboard/mouse input and, in Tailscale mode, runs `tailscale status --json` locally to see if your iPhone is on the same network. Neither leaves the PC; the phone only gets "suggest: pc / phone / none" | verified in code (`relay/idle.py`, `relay/handoff.py`) |
| Bringing the agent back after a restart (`handby agent start`, herdr only) | nowhere: three small files in `~/.handby/` on your PC (`agent-terminal.json`, `agent-note.json`, `agent-recovery.json`): the Herdr terminal's name and folder, the Claude Code session id and its transcript path, and whether Handby started it with full access. No message text, screen text or command line is kept. A hook in your agent folder's `.claude/settings.json` writes the note when Claude Code starts; `handby uninstall` removes it | verified in code (`relay/recovery.py`); tests/test_recovery*.py |
| The transcribed text | your coding agent on your PC, and from there to your agent vendor under your account | verified (adapters in `relay/agents.py`) |
| Spoken replies | made on your PC by the local Kokoro voice; no cloud TTS | verified (`tts_engine = "kokoro"` default) |
| Photos, files and typed text you send from the phone | saved on your PC in `~/.handby/inbox/`, then read by your agent (and so seen by your agent vendor's model). Kept until you delete them | verified (relay inbox) |
| Files the agent shows you, receipts | sent from your PC to your phone over your tailnet or LAN; a copy stays in `~/.handby/outbox/sent/` until you delete it | verified |
| Screenshots (computer control, Mac, off until you turn it on) | your agent vendor's model when the agent looks at them; saved in `~/.handby/screens/` and deleted after 24 hours | verified (`relay/desktop.py`) |
| Teach it once: screen frames, window titles and what you say while it watches | `~/.handby/skills/<task>/` on your PC, kept until you delete the task (panel or `handby learn forget`); your agent vendor's model sees the frames it looks at. Most password and card screens are skipped (a check of the window title and of a focused password field: a heuristic, so say "pause" on anything private) | verified (`relay/learn.py`) |
| Phone calls through a calls service (setup page › Phone calls) | the calls service of whoever invited you, running on their computer: your mobile number, every number you call, what each call is for, the call audio and the summary. From there: their Twilio account (the phone call), Deepgram (hearing), Anthropic (the call's brain) and Cloudflare (its quick tunnel, which carries the call audio). Calls are not recorded; the transcript is kept on the service's computer | verified (`relay/calls_client.py`); the service's side: `relay/managed_calls.py` |
| Incoming calls (call screening, for the person who runs it with their own Twilio number) | the caller's voice and words go to that person's Twilio, Deepgram and Anthropic accounts while the assistant answers; a note and the transcript stay on their computer in `~/.handby/calls/`. Callers on the allow-list skip the assistant | verified (`relay/phone.py`) |
| Phone calls with your own Twilio account | the same providers, under your own accounts; transcripts in `~/.handby/calls/` | verified (`relay/phone.py`) |
| Saved card (only if you add one, for shops without a saved card) | your computer's password store: macOS Keychain or Windows Credential Manager. Handby's files keep only the last 4 digits and the expiry; the security code is never stored. `handby uninstall --purge` deletes it. With the safety helper: in the helper's own folder instead (see below) | verified (`relay/card.py`); helper: inferred |
| Approvals and purchases | `~/.handby/audit.log` on your PC: what was asked (including totals, the card's last 4, email recipients), who answered and when. Kept until you delete it | verified (`relay/approvals.py`) |
| Pairing secret | iPhone Keychain (this device only); the PC keeps only its SHA-256 hash | verified (`relay/pairing.py`, `ios/BossVoice/Pairing.swift`) |
| Feedback from the app (Settings › Feedback) | only when you send it: your words, an optional screenshot, the app version, iPhone model, iOS version and the app's recent activity log (no voice, no messages), through the share sheet to whoever you pick, or by email to the developer's feedback address if the build has one | verified (`ios/BossVoice/Feedback.swift`) |
| TestFlight builds | Apple: crash reports and screenshot feedback you choose to send go to the developer through App Store Connect | sourced (Apple TestFlight) |
| Tailscale mode only: device keys and coordination | Tailscale Inc.; your traffic itself goes peer to peer (WireGuard) | inferred from Tailscale's design |
| App downloads and updates | Apple (TestFlight / App Store); the PC package from its release page | inferred |
| Telemetry, analytics, crash reports from the PC | **none** | verified (no such code) |

## Values you enter on the phone

- A security code (CVV), site password, one-time code, or your address or email, entered on the phone for one
  purchase or login: Face ID signs it, then it goes over the pinned HTTPS straight to the safety helper, never
  the LiveKit channel. It is kept in memory only (about 2 minutes, one use, wiped on Stop or restart). The
  relay types it into the page; the agent only sees ok or the reason. Address and email are handed to the agent
  as text. Only if you switch "save" on are your name, address and email kept in the helper's `profile.json`.
  Label: design intent; tests cover it, the real phone pass is still open.
- **The site name is your defence against look-alike sites.** The phone sheet shows the site the agent named.
  Read it: `amazon.ca.evil.io` is not `amazon.ca`. The relay also checks the browser is on that site over
  https, but the name on the phone is what you approve.
- **Upgrading from plain cards:** older versions kept saved cards in plain `cards.json`. After the upgrade they
  are rewritten sealed, but the old plaintext may survive in free disk sectors or in backups made before.
  Handby can't wipe those. If it matters, replace the card at your bank.
- The seal key sits in the data folder next to the sealed files, and on a Mac it is excluded from Time Machine.
  Sealing protects a copied or backed-up file, not an admin/root account or the helper's own user.

## On your PC

- Settings: `~/.handby/config.json`. Secrets (Deepgram key, LiveKit keys): `~/.handby/.env`, readable only by
  your user.
- With the safety helper (P6, installed with one admin prompt): the saved card, the paired phone and its key,
  the approval tiers, Stop, the purchase log, the audit log, the LiveKit secret and the certificate move out of
  `~/.handby` into a folder only the helper's own OS user can read: `C:\ProgramData\Handby\helper` (Windows) or
  `/var/db/handby` (Mac). The saved card then lives there instead of the Keychain / Credential Manager. A backup
  of the old files (it holds the old LiveKit secret) is kept in an admin-only folder, the last 3 only.
  Uninstall keeps that data (a reinstall restores the phone) unless you choose to purge it. Label: inferred
  until the real-machine passes.
- What you said is **not** written to the relay log by default (`log_transcripts` is `false`; verified in
  `relay/main.py`). Turning it on logs utterances to `relay.log` on your PC only. With it off, the
  agent's spoken replies are logged as their length only (`relay/core.py`).
- Your agent keeps its own history (for example Claude Code or Codex session files) under its own rules.

## What the third parties do with it

Deepgram, your agent vendor and Tailscale each handle data under their own terms and privacy policies, with your
account. Read those for retention and training rules. This app adds no third party beyond the ones you choose.

## Contact

Privacy questions: open an issue in the repository this app was published from.

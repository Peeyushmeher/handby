# Approvals (P4a): who must say yes before the agent acts

Every powerful action goes through one gate: `relay/approvals.py`. The agent asks first, and the relay
blocks until the action is approved, denied, or the request times out.

## Tiers

The tier depends on what the action does, not on what the agent says it intends.

| Tier | Name | How it is approved | Default timeout |
|---|---|---|---|
| 0 | auto | it isn't: the action is allowed and logged | - |
| 1 | voice | the relay asks out loud; you say **"yes &lt;word&gt;"**, with the word it just gave you, **or** tap Yes on the phone card (no Face ID) | 60 s |
| 2 | phone | a card on the phone, then Face ID; the phone's Secure Enclave key signs the exact request | 120 s |
| 3 | pc | never by phone or voice: refused, so you do it yourself at the computer | - |

`payment`, `payment_under_cap`, `money_transfer`, `credential_fill`, `bulk_delete` and `desktop_control_on` can
never go below tier 2: Face ID on every payment, with no under-the-limit skip (O-0139). Everyday browser and app
use (`web_fetch`, `web_search`, `open_app`, the agent's own browser tools) needs no approval. An action not listed is tier 2. The defaults are in `DEFAULT_ACTIONS` (`relay/approvals.py`). Some actions
can never go below tier 3: changing tiers, raising caps, enabling the admin helper or desktop control,
resetting the primary email, exporting the vault, crypto or wire transfers, and disabling the audit log.

## Policy file: `<home>/approvals.json` (edit on the PC only)

```json
{"v": 1, "unknown_tier": 2, "actions": {"send_email": 2, "web_fetch": 0}}
```

Emails and messages (`send_email`, `send_message`, `draft_email`) are tier 0 by default: Face ID is for payments
and big risky actions. To be asked before sending, raise them in the panel, as in the example above.

- Edit it by hand, or in the control panel (**Settings › Permissions › Who must say yes › Save**).
- No phone or voice path writes it.
- If the file can't be parsed, every action becomes tier 3 (fails closed). The panel shows the error.
- Every change is written to the audit log, and the phone says "the approval rules on the computer were changed".
  This applies to changes made in the panel and to edits of the file itself, so a change the agent makes
  behind your back is visible.
- **Limit (P4a): Face ID is not a boundary against a compromised agent until P6.** The relay runs as your
  user, and so does the agent, so a hostile agent *could* edit the files or call the panel's routes. P4a only
  **detects** that, through the audit entry and the spoken notice. What it covers (O-0138):
  - a new phone pairing while one is paired, resuming after Stop from the panel, and lowering any tier in the
    panel all need Face ID on the paired phone (`pair_new_device`, `resume_agent`, `lower_approval_tiers`,
    floor tier 2);
  - edits made outside the relay to `devices.json`, `approval_keys.json`, `desktop.json`, `buy.json`,
    `cards.json` or `stopped` are spoken on the phone and logged (`state_changed`), while the relay runs (every
    15 s) or when it next starts (a baseline kept in the OS keychain / Credential Manager, not in a file);
    approvals check signatures only against the keys the relay holds in memory, and a key file that changed
    while the relay was down isn't trusted (every Face ID gate keeps asking until the phone registers again);
  - Stop is saved (a file and the OS store), so a restart doesn't undo it, and restarting is refused while
    stopped; if the saved state is missing while a phone is paired, the relay starts stopped and says so;
  - removing a phone with a key asks that phone first (`remove_phone`), again every hour; no answer for 24 hours
    = removed. That is still a way round the new-phone Face ID for an agent that can wait out a phone that is
    off for a day (re-test 3 G3; P6);
  - **not covered (P6):** the agent runs as the same OS user as the relay, so it can also reach the OS store.
    An agent that stops the relay and edits both the files and that store entry can undo Stop and change keys
    without a notice. It can also read `.env.livekit` and join the room as the phone itself (then register its
    own key). These hold only once the keys, the baseline and the verifier move to a helper that runs as another
    user (see the P6 plan);
  - the saved card in the OS store is readable by any process of your user (the same Python, on Windows any
    process at all).
  The limits above are what you get **without the safety helper** (the panel says "safety helper: not
  isolated"): Linux, `install.sh` run on its own, or a declined admin prompt. The helper below prevents them.

## The safety helper (P6)

A small service that runs as **another OS user**, so the agent (which runs as you) can't read or change what it
holds. Windows: the service `HandbyHelper` under its own account `NT SERVICE\HandbyHelper`. Mac: the
LaunchDaemon `local.handby.helper` as the hidden user `_handby`. The installer adds it with **one admin prompt**
(UAC on Windows, the .pkg on Mac). Label: **inferred** until the real-machine passes (plan §7.4 Windows, §7.5 Mac).

It holds, in a folder only it can read (`C:\ProgramData\Handby\helper`, `/var/db/handby`): the paired phone,
its Face ID key, the tiers, Stop, the spending caps and the purchase log, the saved card, the LiveKit secret,
the token site's certificate, and the audit log. It also runs `livekit-server` and serves the phone's
`/pair`, `/token`, `/key`, `/stop` and `/resume` itself, so the relay never sees the phone's secret.

What it blocks, even against an agent with a shell (each needs something only the helper holds: a phone
signature, the phone's secret, or an admin prompt):

- joining the room as the phone, pairing or swapping a phone, registering a different key;
- undoing Stop (the phone's Resume, or Face ID; `handby admin resume` needs an admin prompt);
- lowering a tier (Face ID over the exact new tiers), raising caps or touching a tier-3 rule (admin prompt);
- forging a Face ID approval, reading the saved card without an approved payment (each field once, within
  10 minutes), rewriting the audit log.

What it does **not** block:

- **Tier-1 approvals stay relay-trusted.** A voice "yes &lt;word&gt;" or a Yes tap reaches the helper through the
  relay, which the agent can tamper with. So tier 1 is never accepted as proof for anything the helper guards,
  and an action you care about belongs at tier 2.
- The agent can still just *do* things that need no approval (it has your user's shell), and it can stop or
  kill the relay. Stop on the phone still works then: the phone talks to the helper directly.
- A typed card number is visible to the page and to the relay while it is typed (use the shop's saved card).
- Updates: the installer's elevated step runs from your user's folders. An agent that is already hostile when
  you click the admin prompt for an update could have changed it first. Only approve that prompt when you
  started the installer yourself.
- **The admin prompt is only as strong as your account.** If you use Windows as a local administrator with the
  default UAC setting, Microsoft does not treat UAC as a security boundary: an agent can get "admin" through
  known UAC bypasses and then do every admin step (resume, raise caps, pair, remove a phone). Use a standard
  account for daily work, or set UAC to "Always notify". On a Mac, keep sudo's password prompt (no NOPASSWD).
- **A released card is out for good.** After one Face ID-approved payment the agent has typed the number, expiry
  and name, and could use them anywhere. The helper can't tie that to the site or the amount really charged
  (the site is shown on the card, not enforced). Prefer the shop's saved card; use a card with a low limit.
- **The relay's own room identity.** Any program running as you can get the relay's room token from the helper
  and join as "relay" (LiveKit then drops the real one): it could hear the phone's audio and show cards. That is
  the same trust as tier 1, by design; it can never join as the phone.
- Changes made while the relay is down (for example a Stop from the phone) are not read out when it starts
  again; the relay shows the current state (it starts stopped if the helper says so).

**Removing or replacing a phone** (review M1/M2). Removal asked from the computer needs the phone's Face ID yes
on the phone. The phone can remove itself (Settings › Computers › Edit) with no Face ID: it tells the computer,
which drops only that phone (a phone paired before the safety helper must pair again first). There is no "removed after 24 hours with no answer" any more: that let the agent remove the phone alone.
A lost phone, or a phone with no Face ID key, is removed at the computer: `handby admin revoke <id>` (admin
prompt). Once a phone has ever been paired, a new pairing needs the paired phone's Face ID, or
`handby admin pair` at the computer. Only the very first pairing on a new install is open.

Moving an existing install: the admin step backs up the old files into an admin-only folder
(`C:\ProgramData\Handby\backup`, `/var/db/handby-backup`, last 3 kept), imports them with the stricter rules (a
key file that changed outside the relay is not imported; Stop stays on if anything says so), and only then
removes them from `~/.handby`. Your phone keeps working with no re-pair (same certificate) for talking, joining
and Stop. The saved card moves in a second step that runs as you (`handby migrate-user`), because only you can
read your keychain / Credential Manager. Undo: `handby helper rollback` (admin prompt) puts the old files back.

**After moving, pair the phone again once** (`handby admin pair`, admin prompt) to get the full protection
(review S1, round 2 R2): before the helper, the relay (your user, so also the agent) saw the phone's secret, could
read the certificate's key, and could write the files and the OS-store entry that held the phone's Face ID key.
So a moved phone's old secret can still join and Stop, but not Resume or add a key, and its moved Face ID key
signs nothing. Until it pairs again the phone works without Face ID approvals. Re-pairing gives a new secret and
a key the phone sent itself.

**`handby admin ...`** opens a separate administrator window (UAC on Windows; Terminal + sudo on a Mac) that
runs the helper's own copy of the admin tool, from the admin-only program folder, with the helper's own Python
(round 2 R1): nothing from your user's install runs as admin. `admin pair` shows the code there and then the
paired phone's name and Face ID key fingerprint: type yes only if your phone just showed it paired (if its
scan failed, someone else used the code); otherwise it is removed at once. (The app doesn't show the fingerprint
yet: an iOS follow-up.) Approve that admin prompt only when you started the command
yourself.

**Who starts the admin prompt** (round 3, T4). `handby admin ...`, `handby helper rollback` and `handby uninstall`
are started by the CLI in your user's folder, which the agent can edit. An agent that is already hostile can open
the same prompt for the same signed Python with its own arguments, and the prompt still says "Python, verified
publisher". So: approve an admin prompt only right after you typed the command yourself, and on Windows check
"Show more details": the program must be `C:\Program Files\Handby\helper\python\python.exe` and the arguments
`-E -s -m relay.helper.admin ...` (or `relay.helper.install_win`). On a Mac, the admin window is a Terminal running
`sudo`: if you suspect the agent, type the command in a fresh Terminal yourself instead (the agent can change your
shell's startup files, so a `sudo` there could be its own). A pairing made with `admin pair` does nothing (no
signatures, no connection, no Resume) until you type yes in that window; closing it, or no answer within 10
minutes, removes it. Later: an admin-installed Start-menu shortcut to the admin tool. On Windows, a junction swapped into your home folder while the installer runs is checked file by file,
not opened folder by folder as on the Mac (inferred low risk: it needs exact timing during the install).

## How the agent asks

This command blocks until there is an answer:

```
python -m relay.approvals ask send_email --summary "Send the invoice to Sam" --param to=sam@x.com --param subject=Invoice [--timeout 120]
```

- Exit codes: `0` = approved, `1` = denied, timed out, or bad request, `2` = relay not reachable.
- Output: one JSON line, for example `{"id","action","tier","tier_name","decision":"approved|denied|timeout","by","reason"}`.

You can also call the HTTP route directly: `POST http://127.0.0.1:<speak_port>/approvals/request` with
`{"action": str, "params": {str: str}, "summary": str, "timeout_s"?: number}`.

- It has the same guard as `/setup`: the peer must be loopback, the Host must be `127.0.0.1` or
  `localhost:<port>` (this blocks DNS rebinding), and an Origin, if sent, must be the same.
- Parameters are converted to strings and capped: 20 keys, 500 characters per value.
- The maximum timeout is 600 s.

`python -m relay.approvals verify-audit` checks the audit log's hash chain.

## Voice yes (tier 1)

- The relay says: "Approval needed: &lt;summary&gt;. To allow it, say: yes &lt;word&gt;. To refuse, say no."
  The word is a fresh random word each time. It is never returned to the agent.
- **Echo guard:** while a voice approval is waiting, anything transcribed while the relay is speaking is
  dropped. The phone's speaker could otherwise feed "yes &lt;word&gt;" back into the microphone.
- Only the whole utterance **exactly** "yes &lt;word&gt;" counts (case and punctuation are ignored), so an
  echo of the full question never matches.
- "no", "deny", "cancel" or "refuse" denies every waiting voice request.
- A bare "yes" with no word gets one reminder. A "yes" with the **wrong** word denies the request (no guessing
  through the word list).
- Approval answers never reach the agent. Other speech goes to the agent as usual.

## Phone yes (tier 2): data channel messages

All of these use the LiveKit data channel, reliable, topic **`approval`**, and are exchanged only with the
paired phone. Messages from any other identity are ignored. All of them are JSON with `"v": 1`.

**PC → phone**

| type | fields | meaning |
|---|---|---|
| `approval_request` | `id`, `payload` (string), `expires_at` (unix s) | show a card (tier 1 and 2; the tier is in `payload`). It is sent again each time the phone rejoins while the request waits |
| `approval_done` | `id`, `decision` (`approved`/`denied`/`timeout`) | close that card |
| `approval_key_ack` | `key_id`, `ok` (bool), `reason`? | answer to `approval_key` |

**Phone → PC**

| type | fields | meaning |
|---|---|---|
| `approval_key` | `key_id` (≤64 chars), `pub` (base64 of the 65-byte X9.63 uncompressed P-256 point) | register this phone's Secure Enclave key |
| `approval_response` | `id`, `decision` (`approve`/`deny`), `key_id`, `sig` (base64 DER ECDSA) | the answer. `deny` needs no `sig`, and neither does `approve` for a tier-1 card (a plain tap; tier 2 always needs the signature) |

**`payload`** is a compact JSON string with sorted keys:
`{"action","expires_at","id","nonce","params","pc","summary","tier","v"}`.

- **Build the card from the parsed `payload` only.** Don't use any other field. That way, what you see is
  exactly what you sign.
- **The phone signs** the UTF-8 bytes of `payload + "\n" + "approve"`, using
  `SecKeyCreateSignature(key, .ecdsaSignatureMessageX962SHA256, data)`.
  - The key is created with `kSecAttrTokenIDSecureEnclave` and access control `.privateKeyUsage + .biometryCurrentSet`,
    so every signature needs Face ID.
  - The public key comes from `SecKeyCopyExternalRepresentation` (65 bytes).
- **The PC checks** all of the following, using `P256Verifier`:
  - the request is still waiting and not expired;
  - the sender is a paired phone and the key is registered for that phone with the same `key_id`;
  - the signature is valid over exactly that payload.

  If any check fails, the answer is ignored. The request keeps waiting, and the failure is logged as
  `signature_refused`.
- **Keys** are stored in `<home>/approval_keys.json` and trusted on first use, one per paired phone.
  - A different key sent for the same phone is refused. To replace a key, pair again: a new pairing is a new
    device id.
  - Removing the phone (revoke) makes its key useless.
- When to send `approval_key`: after every connect (it is idempotent), or at least once after pairing.

## Desktop control (Mac, O-0139): `relay/desktop.py`

The agent runs `handby control screenshot | click X Y [--right] [--double] | move X Y | type TEXT | key cmd+c |
scroll N | open APP`, which posts to `POST /desktop/do` (the same loopback guard as `/approvals/request`). The
relay does the action with built-in macOS tools: `screencapture` + `sips`, CGEvent through JXA, System Events,
and `open -a`. Inputs are passed as arguments and never pasted into a script.

1. **Off by default.** Only the panel turns it on (**Settings › Permissions › Computer control**, `POST /setup/desktop`).
2. **Face ID once.** Turning it on asks `desktop_control_on` (floor tier 2: a signed card on the phone). After the
   yes, the agent uses the screen, mouse, keyboard, apps and browser freely until it is turned off. Payments,
   password fills and big risky actions still ask each time. Turning it off needs nothing.
3. **The kill switch halts it** at once. Resume needs no new Face ID.
4. **Every action is in the audit log** (`desktop`). Typed text is logged only as its length.

Screenshots are saved to `<home>/screens/` and resized so that image pixels equal click points (Retina is 2x).
The first time, macOS asks for **Screen Recording** and **Accessibility** for the relay's Python.

**Limit:** the same as P4a. The gates hold for an agent that asks first. An agent with full access could post
input events itself. Preventing that needs the P6 helper.

## Buying (O-0144): `relay/buy.py`

The card stays saved in the shop's own account. Handby only sees the last 4 digits the shop shows.

1. `handby buy item --title T --image SCREENSHOT [--url U]`: the picture goes to the phone, and `confirm_item`
   (tier 1) asks "is this the right item?".
2. `handby buy pay --total 22.50 --currency CAD --merchant Amazon --card 5705 --item T`: a `payment` card
   (floor tier 2, Face ID) shows "Total CAD 22.50 on card ending 5705 at Amazon: T". Exit 0 = place the order.
3. `handby buy receipt FILE --payment ID`: the receipt goes to the phone, and the ledger (`<home>/buys.json`)
   records it.

Caps (**Settings › Permissions › Spending caps**, `POST /setup/buy`) are optional and off by default. A payment over the
per-order cap, or over the per-day total for the same currency, is refused without asking. Only the panel
changes them, and the phone is told.

**Limit:** a cap is a Handby rule, not a bank limit. An agent with full access could click Buy without asking.

**Fallback card (`relay/card.py`)**, for shops with no saved card:
- The user saves their own card once in the panel (**Settings › Permissions › Saved card**). It goes into the OS store:
  macOS Keychain or Windows Credential Manager, through `keyring`. Handby's files keep only the last 4 digits
  and the expiry. The security code is never stored.
- After a Face ID-approved `buy pay` for that card (same last 4, within 10 minutes) that names the shop's
  website (`--site smallshop.ca`, shown on the card and signed), the agent clicks a field and runs
  `handby card fill number|expiry|name --payment ID`. It is typed only when the front app is a browser on that
  site over https (O-0138 S2); anything else (another app, another site) is refused and logged. The relay types the value with System Events
  on the Mac, and with SendInput on Windows (Chrome, Edge or Brave; not Firefox). The value is never returned to
  the agent and never logged. Each field is filled once per payment. If the check fails after the value was
  taken out (the window changed just before typing), that field is used up and the error says so.
- **Windows ceiling:** the Mac asks the browser for the page's real address. Windows has no such API without
  extra software, so Handby reads the *displayed* address-bar text with UI Automation (`relay/wintype.py`, a
  read-only PowerShell script). It uses only the browser's own address bar under its toolbar, never a text box in
  the page. It refuses when there is no single address bar (full screen, some pop-ups), when the bar is being
  edited (focused), and when it doesn't visibly show `https://`. Chrome and Brave hide it by default:
  right-click the address bar and pick "Always show full URLs". A program that types a shop address into the bar
  and then clicks back into the page can fool this check. The Mac's check can't be fooled that way. Everything is
  read again just before typing, and the window must still be in front when SendInput runs.
  - So the address check stops mistakes and page tricks, not a hostile agent. An agent running as you can read
    the saved card anyway (the OS store, or `card_release` in the owner role).
  - Each address read takes 2-3 s, and the URL is read early in it. After the second read, only the window is
    checked. A navigation or tab switch inside the same window in that gap isn't noticed.
  - The keys go wherever focus is. A frame on the shop's page that grabs focus, or a keyboard hook, gets them.
    That's true of any typing.
- Mac: the in-script check also refuses an address with `user:pass@` before the host (UNTESTED ON MAC).
  Linux: cards can be saved but are never typed.
- **Limit:** until the P6 helper runs as another OS user, this can't stop a hostile agent. It runs as the same
  user, Credential Manager has no per-app lock, and a typed number is visible in the page. That's why the
  shop's saved card is the default.

**Card typed on the phone, one purchase (O-0187; off by default, Mac with the safety helper only):**
- Switch it on at the computer: `handby admin phone-card on` (admin prompt; no restart). The agent can't.
- On the iPhone: **Settings › Add a card for one purchase**. Number and security code are secure fields (iOS's
  own keyboard, no dictation: never say a card number out loud). Face ID sends it over the pinned HTTPS
  straight to the safety helper (`POST /card_nonce`, then `POST /card`); the relay never sees it. Only for a
  same-Wi-Fi (pinned) pairing made with `handby admin pair` after the helper was installed: that QR carries
  `card=1` and the phone keeps it with the pairing; the phone decides from that, not from what the computer says.
  The value is typed by `osascript` reading its script on stdin, never as a process argument.
- The helper keeps it **in memory only**, for 30 minutes and one payment: the first payment that releases it
  owns it; it is gone once all four fields (number, expiry, name, security code) are out, after 30 minutes, on
  Stop, on `phone-card off`, or when the helper restarts. `handby card list` shows it as `once`.
- **What the AI can and can't do:** it can't get the card until you approve a payment with Face ID. That
  payment must name the website (`--site`), which is the big line on the Face ID card; the helper refuses a
  card for a payment without one. After that payment, the computer side has the number: the relay types it
  into the page, and a hostile agent could read it there. Use a card with a low limit or a virtual card.

## Kill switch

These all do the same thing:
- **Stop** on the phone (`{"cmd":"stop"}` on topic `control`);
- saying **"stop stop stop"**;
- **Settings › Permissions › Stop the agent now** in the panel (`POST /setup/stop`).

What happens:
- the agent's process tree is killed and speech stops;
- every waiting approval is denied (logged as `by: kill-switch`);
- every new request is denied, even tier 0, until resume.

Resume with `{"cmd":"resume"}` from the phone, or the panel's **Resume** button.

The parts outside the relay are not built yet: pausing the admin helper, the browser profile and the
password manager. They wait for P4b and P6.

## Talking on the computer (O-0153, `pc_voice`; on for new installs since O-0208)

With `"pc_voice": true` in config.json, the desktop window's main screen is talking to the agent (`/setup#talk`;
`/voice` redirects there). Only one side is live at a time, the phone or this PC.

- **Default (O-0208).** `handby init` writes `"pc_voice": true` into a new install's config.json. An existing
  config keeps its value (a missing key still means off; `relay/config.py` did not change). For a new install this
  turns on: the talk socket `/voice/ws`, the handoff phrases ("connect me on my computer", "I'm heading out") and the
  phone's Use computer button, and a tier-1 voice yes said at the PC while it is live (see below). With it off, the
  talk screen shows the state and Stop, and says how to turn it on (edit config.json, then `handby restart`).
- **The talk socket connects on the first press of Talk here, not when the window opens.** Until someone presses it
  in this window, "connect me on my computer" and the phone's Use computer are refused ("Press Talk here in the
  window first"). After a first press a dropped socket reconnects by itself.
- **Stop is one tap on every screen** of the window: the round Stop on the talk screen, a Stop pill in the header of
  Setup and every Settings screen, and Settings › Permissions › Kill switch. All three are the same `POST /setup/stop`;
  a tap within a second of it flipping is ignored, so a double tap can't send Resume. Every switch is spoken on the side that loses it and audited as
`handoff` {to, from, by}.

- The PC mic turns on only when you press the mic button on the PC. A spoken phrase, the phone, or the relay never
  turns it on. Each switch and each page load starts with the mic muted.

**What can switch** (O-0192). Every switch goes through one path: it is spoken on the side that loses it and audited
as `handoff` with a `by` from a fixed list (the phone's own text never reaches the log).

| Trigger | `by` | Can open the PC mic? |
|---|---|---|
| The mic button on the talk screen | `pc mic` | yes, the only one |
| "Take over" / "Use phone" on the talk screen | `pc button` | no |
| The paired phone's **Use computer** / **Use phone** button (`{"action":"handoff"}` on `control`, paired phone only) | `phone button` | no |
| A spoken phrase on the live side ("connect me on my computer", "I'm heading out") | `voice` | no |
| Unmuting the phone while the PC is live | `phone unmute` | no |
| The talk window closing or a second window opening | `pc window closed` / `new pc window` | no |
| **Switch** on the phone's suggestion banner | `phone suggest` | no |
| The agent, an HTTP route, a timer, the suggestion itself | never switches | no |

- **A remote tap moves the replies.** Use computer on the phone works from anywhere. After it, replies play on
  the PC speaker even if nobody is there, and so does a spoken approval question. Anyone in the room hears them.
  This is the same exposure as saying "connect me on my computer" today. The phone says "Moved to your computer" and
  shows "Live on your computer"; Use phone or unmuting the phone takes it back.
- **A switch works while stopped.** Stop holds the agent, not the speaker: the phone button and the phrase still move
  the live side while stopped (and are audited). Nothing reaches the agent until resume, and the PC mic stays muted.
- **Switch suggestions** (`"pc_voice_suggest": true`, off by default; it needs `pc_voice` too). Only the phone's
  banner offers a switch (the talk page shows none): to the PC when you come back to it (no keyboard or mouse input
  for 5 min, then input, with the phone at home), and back to the phone when the PC is live and nothing was typed
  or heard there for 5 min. A suggestion never switches by itself: only your tap on **Switch** does, and the PC mic stays muted after it.
  A suggestion shows for up to 2 minutes. None is shown while the PC is speaking, while stopped, while an approval
  waits, or within 30 s of the agent using desktop control (its input is not you). Each direction shows at most once per 30 minutes; a dismissed one stays quiet
  for 2 hours. If the idle time or "at home" can't be read, there is no suggestion. The idle time is read on this
  PC and never leaves it; in Tailscale mode "at home" comes from the local `tailscale status` (the phone is a
  direct peer on a LAN address), which is an inference and can be wrong. "You're at your computer" means keyboard or
  mouse input from anything running as you on this PC, not proof it was you: the agent's own scripts (outside
  desktop control) can raise or keep down the banner. A tap is still needed, and the agent can already switch
  without one through the talk page (see above), so this adds nothing beyond that.
- While the PC is live, a spoken approval question plays on the PC, and a tier-1 voice yes said there counts like
  one said into the phone (the relay trusts both the same way). Tier 2 (Face ID) is unchanged: it is only ever
  answered on the phone.
- "stop stop stop" is only heard on the live side. The phone's Stop button and the talk page's Stop button always
  work, whichever side is live.
- The talk page holds no secret. Its socket must send the install's local token as its first message within 3 s,
  and it gets the same loopback / Host / Origin guard as the panel.
- Limit: "only from a click" is a rule of the page, not the server. A program running as you can read the token and
  take over the PC voice with the mic on, without a click (the same-user ceiling above). Then whatever it plays is
  heard as you, including a tier-1 voice yes. The sign you'd see: the phone says "Moved to your computer".

## Audit log: `<home>/audit.log`

- The log is JSON lines, one per event: `requested`, `decided` (with the decision and who made it),
  `policy_changed`, `key_added`, `key_refused`, `signature_refused`, `kill_switch`.
- Each line carries `prev`, the SHA-256 of the previous line, so editing or deleting a line breaks the chain.
  The panel then shows "CHAIN BROKEN".
- The voice word is never logged.
- **Limit:** the log is append-only by convention and the chain makes tampering detectable, but your own
  user can still delete the whole file. Writing it from the helper (P6) is the fix.
- There is no automatic retention yet.

## Control panel: Settings › Permissions

The window opens on the talk screen once a phone is paired (on the setup screen before that). The gear opens Settings;
**Settings › Permissions** shows:
- the kill switch state with its Stop / Resume button;
- requests waiting for an answer, each with a **Refuse** button (refusing is always safe; approving from
  the panel is not offered);
- the tier for each action (dropdowns; tiers below the floor are disabled);
- the last 20 audit entries, and whether the hash chain is intact.

## Admin installs (Windows, opt-in: installer `--admin-install`)

A LocalSystem install service (`relay/helper/elevate.py`) installs one MSI or winget package per Face ID
approval. It re-checks everything itself and trusts only the phone keys pinned in its own admin-only dir
(`phones.json`). Only `handby admin pair` (admin prompt) writes it:

- `--admin-install` pins **no** phone. The helper's list of phones is not trusted, so the installer doesn't offer it.
  After installing, run `handby admin pair` at the PC to enroll your phone. A reinstall starts with no pins (pair
  again) and keeps the install service's audit log.
- `handby admin pair` adds only the phone you just confirmed, and only if its key still has the fingerprint shown.
- `handby admin revoke ID` also removes that phone's pin.

**Limits.**
- Pinning trusts what you confirm on the PC, and the key fingerprint comes from the helper. Today the phone does
  not show its own fingerprint, so you can't compare the two yet.
- Only the publisher is bound, not the package. For an MSI, the card's name and version are what the agent wrote.
  The check is that the file is validly Authenticode-signed by a certificate whose name (CN) equals the approved
  publisher. So any MSI signed by that publisher passes: an older vulnerable version, or any other product of it.
- There is no issuer or thumbprint pin, so a certificate from another CA with the same CN also passes.
- For winget, the manifest for that exact id and version must list the approved publisher, installer URL and
  SHA-256.

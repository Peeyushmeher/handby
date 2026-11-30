# Network: your tailnet or your home LAN

Everything runs between your phone and your PC on a network you control. Pick one mode in `handby init`
(`network.mode` in `~/.handby/config.json`): `"tailscale"` (suggested) or `"lan"`.

Labels: **verified** = checked on the developer's PC or in the code. **sourced** = from the vendor's docs (named).
**inferred** = reasoning or a plan that has not been run end to end.

> **Status.** The config, the LAN certificate (`relay/tls.py`), the relay's bind rules, the pairing routes and the
> firewall rules (installer, Windows and macOS) are shipped. The app's "home network only" message is pending.

## Side by side

| | Tailscale (suggested) | Home LAN |
|---|---|---|
| Works away from home | yes | **no**. On mobile data or another Wi-Fi the app will say "Your PC is only reachable on your home network" (pending). Things the agent sends with `speak`/`show` queue on the PC and arrive when you reconnect (verified: existing queue) |
| What the QR code carries | your PC's tailnet IP, port and the SHA-256 fingerprint of its certificate | the PC's LAN IP, port and the SHA-256 fingerprint of its certificate |
| Pairing and token requests | HTTPS with the same self-signed, pinned certificate as LAN mode, inside the tailnet's WireGuard (since v0.1.2; the app accepts only https pair links) | HTTPS with a self-signed certificate made on your PC (`~/.handby/tls/`, valid 10 years); the app pins its fingerprint from the QR code, so no profile or CA install is needed (cert and app pinning shipped) |
| Call signalling (LiveKit) | plain `ws` to the tailnet IP, encrypted by WireGuard on the way (`wss` through `tailscale serve` is not set up by `handby init`) | plain `ws` with 2-minute tokens (see the warning below) |
| Voice and audio | WebRTC, encrypted with DTLS-SRTP, directly over the tailnet | the same, over your LAN (inferred from the WebRTC standard) |
| iPhone permissions | microphone (Local Network not needed, inferred: Tailscale is a VPN interface) | microphone **and Local Network**; if you tap "Don't allow", nothing works. Fix it in Settings › Privacy › Local Network |
| PC firewall | usually no prompt | rules for TCP 7880, 7881, 8788 and UDP 50000–50100, Private profile only (planned installer step, asks for admin first) |
| Addresses the PC listens on | your tailnet address + `127.0.0.1` | your LAN address + `127.0.0.1` |

The relay **never** listens on `0.0.0.0` (all interfaces): an empty or `0.0.0.0` host makes it refuse to start
(verified, `tests/test_main.py::test_empty_host_refuses_to_bind_all_interfaces`).

## Tailscale mode

1. Install Tailscale on the PC and the iPhone, same tailnet.
2. In the Tailscale admin console, enable MagicDNS and HTTPS certificates. Serve needs them (sourced:
   tailscale.com/docs/features/tailscale-serve).
3. Optional, not done by `handby init` and not tested: publishing the ports with `tailscale serve` and a
   publicly trusted certificate. Expected commands (inferred, not run yet):

   ```
   tailscale serve --bg --https=443 http://127.0.0.1:8788
   tailscale serve --bg --https=7443 http://127.0.0.1:7880
   tailscale serve status
   ```

   `tailscale serve reset` undoes them. Serve proxies WebSocket upgrades (sourced: it uses Go's reverse proxy,
   which passes `Upgrade`), but a LiveKit client connecting through it has not been tested yet.
4. Things that break: the PC or phone logged out of Tailscale, or Tailscale stopped. `handby doctor`
   checks `tailscale status`.

`tailscale serve` is not Funnel: it is reachable only by devices in your tailnet, not the internet (known, not
re-checked today).

## LAN mode

- **Give the PC a fixed address.** In your router, add a DHCP reservation for the PC. If its IP changes, the
  phone can't find it and you must run `handby pair` again (automatic re-discovery with mDNS is planned for a
  later release).
- **Mark the network Private on Windows** (Settings › Network › your connection › Private). The firewall rules
  apply only to the Private profile, so on a Public network the phone is blocked.
- **The iPhone must be on the same network**, with no VPN active on the phone.
- **Networks where it won't work:** guest Wi-Fi or "AP / client isolation" (devices can't see each other), many
  office and hotel networks, mesh systems that filter traffic between devices.
- iOS allows plain connections to local IP addresses once the app declares `NSAllowsLocalNetworking` (sourced:
  Apple's NSAllowsLocalNetworking reference: it allows "IP addresses using IPv4 or IPv6").

### Warning: plain `ws` signalling on the LAN

The LiveKit iOS SDK (2.19.0) gives the app no way to trust a self-signed certificate for its signalling
connection (verified by reading its source: its WebSocket session has no certificate-challenge handler). So in
LAN mode the signalling uses plain `ws`, unencrypted. The pairing and token requests are still HTTPS with the
pinned certificate, and the audio is still encrypted.

The risk (inferred): someone on the same Wi-Fi who captures the signalling traffic can copy the room token and
join as your phone until the token expires. A phone joined that way can talk to your agent, which has full
access to your computer, hear its replies and tap low-risk (tier 1) approvals; Face ID approvals still need the
real phone. That is why LAN tokens last only **2 minutes** (24 hours on Tailscale), and why **LAN mode is for a
trusted home network only** (the setup page says so). If other people use your Wi-Fi, use Tailscale mode.
Encrypted LAN signalling is planned once the SDK allows a pinned certificate.

## Ports

| Port | What | Reachable from |
|---|---|---|
| 8787 | local `speak` / `show` endpoint used by the agent | `127.0.0.1` only |
| 8788 | pairing and token (HTTPS on LAN) | the phone |
| 7880 | LiveKit signalling | the phone |
| 7881 (TCP), 50000–50100 (UDP) | LiveKit media | the phone |

All ports can be changed in `config.json` (`speak_port`, `token_port`, `livekit_port`). `handby doctor`
names any port another program already uses.

# Desktop apps (O-0172)

The control panel used to be a web page opened in the browser. These are the real apps around it:

| | Windows | Mac |
|---|---|---|
| Lives in | tray icon (status dot) | menu-bar item (status dot) |
| Window | the control panel, in its own window | the control panel, in its own window |
| Found in | Start menu, Desktop | /Applications, Launchpad, Spotlight |
| Starts at logon | Startup folder shortcut (`--background`: tray only) | its own login item (`SMAppService`) |
| Built by | `desktop/app.py`, at install, with Windows' own C# compiler | `desktop/mac/build_app.sh`, on the release Mac, inside `build_pkg.sh` |
| Source | `windows/HandbyApp.cs` | `mac/main.swift` |

The relay itself still starts at logon the way it always did (Task Scheduler / launchd). The apps only show it:
they read `<home>/config.json` (port) and `<home>/.local-token`, poll `/setup/status` every 5 s, and open
`/setup#t=<token>` in their window. Closing the window or the icon never stops the relay. Since O-0208 the window
opens on the talk screen once a phone is paired (the setup screen before); the gear opens Settings, one screen each.

## Stack choice: native shells, no new dependencies

Considered: pywebview + pystray inside the installed Python; Tauri; native shells.

- **pywebview + pystray**: about ten new packages to pin and hash (pythonnet, clr_loader, cffi, pyobjc-core and
  several pyobjc frameworks...), pystray and pywebview both want the Mac main thread, and the result is a Python
  script, not a bundle: nothing to sign or notarize as an app.
- **Tauri**: a Rust toolchain plus a crate tree in CI for a window and an icon; signs fine, but the heaviest build.
- **Native shells (chosen)**: the Mac app is ~230 lines of Swift on AppKit + WebKit (part of macOS), compiled with the
  Command Line Tools that `build_pkg.sh` already needs, signed with Developer ID (hardened runtime) and shipped
  inside the already-notarized `.pkg`. The Windows app is ~280 lines of C# on WinForms (part of Windows), compiled
  at install time by the .NET Framework 4 `csc.exe` that ships with Windows 10/11. Its window is Microsoft Edge in
  app mode (no tabs, no address bar, its own profile), also part of Windows, so there is no web view runtime to
  ship. **No new package, crate or npm dependency**, so nothing to add to the hash locks.

Naming: both apps get `APP_NAME`, `APP_SLUG` and the token header from `relay/naming.py` through a generated
`Naming.cs` / `Naming.swift` (`python desktop/app.py naming cs|swift`); the sources never spell the name.

Look: the panel now uses the iPhone app's "Pebble" design (`ios/BossVoice/Pebble.swift`): warm paper / warm black,
coral accent, sage for OK, Fraunces titles and DM Sans text (the same OFL font files, in `relay/fonts/`). The
status dot colours in the tray / menu bar are the same Pebble colours. The status line ("Phone connected",
"Pair your iPhone"...) follows one set of rules in the C#, the Swift and the panel's JS; `tests/test_desktop_app.py`
runs `desktop/app.py SUMMARY_CASES` through the real Windows binary (and the Swift one on a Mac).

## Signing: what is still needed

- **Mac**: `build_app.sh` signs with the **"Developer ID Application"** identity. The signing keychain is known to
  hold "Developer ID Installer" (for the `.pkg`); the Application certificate has to be added from the same Apple
  developer account before the next pkg build. Until then: `SKIP_SIGN=1`.
- **Windows**: the exe is compiled on the user's own PC, so it carries no download mark and SmartScreen does not
  stop it, but it is not Authenticode-signed. Signing means shipping a prebuilt exe plus a code-signing
  certificate (a purchase: the user's call). `build_windows()` would then copy the signed exe instead of compiling.

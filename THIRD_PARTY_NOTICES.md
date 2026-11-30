# Third-party components

Handby itself is Apache-2.0 ([LICENSE](LICENSE)). The installers download these components from their
own publishers onto your computer. This repository does not redistribute any of them. Each one stays
under its own licence.

"Checked" = read from the installed package's metadata on 2026-11-24. "Upstream" = the project's
published licence, not read from package metadata. Versions are the ones pinned in `requirements.txt`
and the installers.

| Component | Version | Licence | Source of the licence |
|---|---|---|---|
| livekit (Python SDK) | 1.3.0 | Apache-2.0 | checked |
| livekit-api | 2.0.1 | Apache-2.0 | checked |
| livekit-server (binary) | 1.13.11 | Apache-2.0 | upstream (github.com/livekit/livekit) |
| aiohttp | 3.14.5 | Apache-2.0 AND MIT | checked |
| python-dotenv | 1.2.4 | BSD-3-Clause | checked |
| kokoro-onnx | 0.6.1 | MIT | checked (bundled LICENSE file) |
| Kokoro-82M voice model files | v1.0 | Apache-2.0 | upstream (hexgrad/Kokoro-82M) |
| onnxruntime | 1.32.0 | MIT | checked |
| phonemizer | 3.6.0 | **GPL-3.0-or-later** | checked |
| espeakng-loader (ships the espeak-ng library and data) | 0.2.4 | espeak-ng is **GPL-3.0-or-later**; the package sets no licence field | upstream (github.com/espeak-ng/espeak-ng) |
| numpy | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | checked |
| qrcode | 8.2 | BSD | checked |
| colorama (Windows only) | 0.4.6 | BSD | checked |
| cryptography | 50.0.2 | Apache-2.0 OR BSD-3-Clause | checked |

**GPL note.** phonemizer and espeak-ng (used by the local Kokoro text-to-speech) are GPL. pip installs
them on your computer from PyPI. Handby calls them as installed libraries and does not ship them in any
bundle. If you redistribute a bundle that contains them, the GPL's terms apply to that bundle.

Coding agents (Claude Code, Codex CLI, and the others) are not bundled. Each one is its vendor's software
under its vendor's terms. The iPhone app is built with the LiveKit Swift SDK (Apache-2.0, upstream).

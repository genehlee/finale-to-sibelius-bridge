# Finale (.musx) → Sibelius Bridge

An open-source desktop utility that converts Finale `.musx` scores into MusicXML (`.mxl`) alongside a custom-generated **Sibelius ManuScript (`.plg`) layout patch**—preserving system breaks, page breaks, and precision EVPU coordinate overrides without requiring a working Finale installation.

## How It Works
1. **Standalone `.musx` Parsing:** Uses `jsawruk/finale-file-parser` to decode Finale's internal Enigma XML (`score.datx`) and emit a clean semantic `.mxl` baseline.
2. **EVPU-to-Space Extraction:** Extracts system/page breaks and manual X/Y offsets (`24 EVPUs = 1 Space`) into a validated `PatchManifest` JSON.
3. **Dynamic ManuScript Compilation:** Compiles a score-specific `.plg` plugin (modeled on `MakeMusicInc/DoletSibelius`) and installs it directly into Sibelius's `Plugins/FinaleBridge` folder.
4. **Cross-Platform Desktop App:** Wraps the Python engine inside a lightweight **Tauri v2** app (`.dmg` for macOS, `.msi` for Windows).

## Repository Layout
* `core-engine/` — Python Enigma layout extractor, Pydantic schemas, ManuScript compiler, and visual QA diff tool.
* `sibelius-runtime/` — Base Sibelius ManuScript `.plg` runtime template.
* `desktop-app/` — Tauri v2 + React/TypeScript desktop application and Rust OS bridge.
* `docs/` — Complete system architecture and agent delegation plan.
* `.github/workflows/release.yml` — Automated cross-platform release builds.

## Local Development
```bash
# 1. Install Python engine
cd core-engine
pip install -e ".[qa]"

# 2. Run desktop app in dev mode
cd ../desktop-app
npm install
npm run tauri dev
```

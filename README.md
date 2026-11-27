# Finale (.musx) → Sibelius Bridge

Finale2Sibelius converts Finale `.musx` scores into compressed MusicXML (`.mxl`) and a score-specific Sibelius layout plug-in (`.plg`). You need Sibelius to import the score and apply the patch, but you do not need Finale for conversion.

## Quick start for musicians

1. Open [GitHub Releases](https://github.com/genehlee/finale-to-sibelius-bridge/releases). Under **Finale2Sibelius v0.1.0 → Assets**, download and run the `.msi` installer on Windows (x64), or open the `.dmg` for your Mac (Apple silicon or Intel) and drag the app into Applications. If the release is not listed, the installers are not public yet: the [release workflow](.github/workflows/release.yml) creates a draft that a maintainer must publish.
2. Launch Finale2Sibelius and drag one or more `.musx` files (or a folder containing them) into the window. Keep **Hybrid** for a first pass. Click **Convert & Install Sibelius Patch** for one score, or **Convert N Scores Sequentially** for a batch.
3. Find the `.mxl`, `Patch_<score>.plg`, and manifest in `FinaleBridge_Output` next to the source score. The app also copies the plug-in into your Sibelius user plug-ins folder. If Sibelius was already running and the new plug-in is missing from the menu, restart Sibelius.
4. Open the generated `.mxl` in Sibelius, then choose **Home > Plug-ins > FinaleBridge > Patch <score> (hybrid)** (or the matching `strict` patch). The patch acts on the **active score**, so check that the right score is open. Review the result and save it as a `.sib` file. For batches, open and patch each score manually.

## CLI usage

From the repository root, after activating the Python environment set up below:

```sh
f2s-engine "My Score.musx" --out-dir "out" --plg-out "out/Patch_My Score.plg" --template "sibelius-runtime/template.plg" --preset hybrid
```

- `--out-dir` is where the `.mxl` and `<score>_manifest.json` go. `--plg-out` is the full filename for the generated `.plg`; `--template` points to the runtime template. All three are required.
- `--preset hybrid` (the default) keeps supported breaks and manual offsets while leaving Sibelius Magnetic Layout on. `--preset strict` compiles all extracted overrides and suppresses Magnetic Layout on matched objects.
- The CLI generates the plug-in but does not install it. Copy the `.plg` to `%APPDATA%\Avid\Sibelius\Plugins\FinaleBridge\` on Windows or `~/Library/Application Support/Avid/Sibelius/Plugins/FinaleBridge/` on macOS. Create the folder if needed, then follow the Sibelius steps above.

To compare a reference PDF exported from Finale with a PDF exported from Sibelius **after** applying the patch, install the `qa` extra and run:

```sh
f2s-diff --finale "Finale.pdf" --sibelius "Sibelius.pdf" --report "out/layout-diff.html"
```

The self-contained HTML report shows page-by-page similarity (SSIM) and highlights changed regions. Exit codes are `0` for a pass, `1` for layout divergence, and `2` for a usage or input error.

## Supported layout features and known normalizations

- The patch restores system and page breaks, sets page dimensions, margins, and staff size, and converts supported manual object offsets from Finale EVPUs to Sibelius staff spaces (24 EVPUs per staff space at 100% scale). Offsets are applied only to objects the plug-in can match after MusicXML import.
- Custom or microtonal key signatures fall back to C major. Warnings identify affected measures; review their pitches in Sibelius. Orphan entries not placed in any measure frame are omitted and reported. Check the conversion warnings in the desktop app or the manifest; the result is not a pixel-for-pixel copy.

## Local development and testing

Use Python 3.12 (the CI version; the engine requires 3.12+). Starting from the repository root, choose your platform:

**Windows (Git Bash)** — with the Windows Python launcher installed:

```bash
cd core-engine
py -3.12 -m venv .venv
source .venv/Scripts/activate
```

**macOS (zsh or Bash):**

```sh
cd core-engine
python3.12 -m venv .venv
source .venv/bin/activate
```

With the environment active, run from `core-engine/` on either platform:

```sh
python -m pip install -e ".[dev,qa]"
python -m pytest
```

For desktop development, also install Node.js 22.12 or newer and stable Rust. On Windows, use the x64 MSVC Rust toolchain, Visual Studio Build Tools with **Desktop development with C++**, and WebView2. On macOS, install Xcode Command Line Tools (`xcode-select --install`) and use Python and Rust that match your Mac’s architecture.

Tauri expects a target-named PyInstaller sidecar under `desktop-app/src-tauri/binaries/`. Build it from `core-engine/` in the active Python environment before launching Tauri:

**Windows x64 (Git Bash):**

```bash
python -m pip install pyinstaller
python -m PyInstaller --onefile --paths src --name f2s-engine-x86_64-pc-windows-msvc src/cli.py
mkdir -p ../desktop-app/src-tauri/binaries
cp dist/f2s-engine-x86_64-pc-windows-msvc.exe ../desktop-app/src-tauri/binaries/
```

**macOS (Apple silicon or Intel):**

```sh
python -m pip install pyinstaller
target="$(rustc -vV | awk '/^host:/{print $2}')"
python -m PyInstaller --onefile --paths src --name "f2s-engine-$target" src/cli.py
mkdir -p ../desktop-app/src-tauri/binaries
cp "dist/f2s-engine-$target" ../desktop-app/src-tauri/binaries/
```

Then, from `core-engine/` on either platform:

```sh
cd ../desktop-app
npm ci
npm run typecheck
npm run tauri dev
```

Rebuild and copy the sidecar after editing the Python engine. The `sibelius-runtime/` directory contains the plug-in template; `.github/workflows/release.yml` builds and packages the Windows and macOS installers on `v*` tags.

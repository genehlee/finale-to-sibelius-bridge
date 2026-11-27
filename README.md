# Finale to Sibelius Bridge

Convert Finale (`.musx`) scores to Sibelius without Finale installed.

The app turns your `.musx` score into two things:
- A MusicXML file (`.mxl`) that Sibelius can open
- A matching Sibelius plug-in that restores page setup, system/page breaks, and supported layout positions

## How to use it

1. **Download and install:** Go to [Releases](https://github.com/genehlee/finale-to-sibelius-bridge/releases) and download the installer for Windows (`.msi`) or Mac (`.dmg`).
2. **Convert your score:** Open **Finale2Sibelius** and drop your `.musx` file(s) or a folder into the window. Leave **Layout Preset** on **Hybrid** for most scores, then click **Convert & Install Sibelius Patch**.
3. **Open in Sibelius:**
   - For a single score, Sibelius opens the `.mxl` automatically if **Open generated `.mxl` in Sibelius** is checked. Otherwise, open the `.mxl` file from the `FinaleBridge_Output` folder created next to your `.musx` file.
   - If Sibelius was already open before you converted the score, restart Sibelius so it picks up the new plug-in.
4. **Apply the layout patch:** With that score open in Sibelius, go to **Home > Plug-ins > FinaleBridge** and choose **Patch `<score>` (hybrid)** (or `(strict)`). Check the score, make any final adjustments, and save it as a `.sib` file.

> **Hybrid vs. Strict:** **Hybrid** keeps breaks and custom text positions while letting Sibelius handle collisions. **Strict Finale Match** locks every supported Finale position and disables Magnetic Layout on those items.

## Good to know

- The result is a close starting point, not an exact copy—always proofread before printing.
- Custom or microtonal key signatures fall back to C major, and unattached Finale items are skipped. The app lists any affected measures in its log.
- For multiple scores, convert them together as a batch, then open each `.mxl` file in Sibelius and run its matching patch.

---

<details>
<summary>For developers &amp; CLI users</summary>

### CLI usage

After setting up the Python environment below, run from the repository root:

```sh
f2s-engine "My Score.musx" --out-dir "out" --plg-out "out/Patch_My Score.plg" --template "sibelius-runtime/template.plg" --preset hybrid
```

- `--preset` accepts `hybrid` (default) or `strict`.
- Copy the generated `.plg` into `%APPDATA%\Avid\Sibelius\Plugins\FinaleBridge\` (Windows) or `~/Library/Application Support/Avid/Sibelius/Plugins/FinaleBridge/` (macOS), then open the `.mxl` in Sibelius and run the plug-in.

To compare a Finale reference PDF against a patched Sibelius PDF (`qa` extra required):

```sh
f2s-diff --finale "Finale.pdf" --sibelius "Sibelius.pdf" --report "out/layout-diff.html"
```

Exit codes: `0` pass, `1` layout divergence, `2` usage/input error.

### Local development and testing

Requires Python 3.12+.

**Windows (Git Bash):**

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

Install dependencies and run tests from `core-engine/`:

```sh
python -m pip install -e ".[dev,qa]"
python -m pytest
```

For the desktop app, install Node.js 22.12+ and stable Rust (Windows: x64 MSVC toolchain, Visual Studio Build Tools with **Desktop development with C++**, and WebView2; macOS: `xcode-select --install` with matching architecture).

Build the PyInstaller sidecar from `core-engine/` before launching Tauri:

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

Then run from `desktop-app/`:

```sh
npm ci
npm run typecheck
npm run tauri dev
```

Rebuild and copy the sidecar whenever the Python engine changes. `.github/workflows/release.yml` packages Windows and macOS installers on `v*` tags.

</details>

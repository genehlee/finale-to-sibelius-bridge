# Agent Delegation Playbook & Tauri Scaffold Guide

Use this playbook to initialize the `finale-to-sibelius-bridge` repository and delegate isolated, parallel workstreams to your coding agents without merge conflicts.

---

## 1. Repository Bootstrap & Scaffolding Commands

Run these commands once after unzipping `finale-to-sibelius-bridge.zip` to initialize Git and verify the workspace:

```bash
cd finale-to-sibelius-bridge
git init
git checkout -b main

# 1. Verify Python core engine environment
cd core-engine
python3 -m venv .venv
source .venv/bin/activate   # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cd ..

# 2. Scaffold missing Tauri / Node manifests (package.json, Cargo.toml)
cd desktop-app
npm init -y
npm install react react-dom @tauri-apps/api @tauri-apps/plugin-dialog @tauri-apps/plugin-shell
npm install -D typescript vite @vitejs/plugin-react @tauri-apps/cli
cd ..

git add .
git commit -m "chore: initial monorepo scaffold and starter modules"
```

---

## 2. Copy-Pasteable Agent Task Prompts

Each prompt below is scoped to specific directories and contracts so multiple agents can work in parallel.

### Agent 1: Enigma XML Extractor & `.mxl` Pipeline
* **Scope:** `core-engine/src/layout_extractor.py`, `core-engine/schemas/patch_schema.py`, `core-engine/tests/`
* **Prompt:**
  > You are working on the Python backend in `core-engine/`. Your job is to complete `src/layout_extractor.py` on top of `jsawruk/finale-file-parser`.
  > 1. Inspect how `finale-file-parser` exposes `EnigmaDocument` records (`measSpec`, `gfhold`, `ent`, `detail` tables for expressions, smart shapes, and tuplets).
  > 2. Implement full extraction of:
  >    - System breaks and page breaks (`MeasureBreakPatch`)
  >    - Page dimensions, margins, and staff scaling percentages (`PageGeometry`)
  >    - Manual EVPU horizontal/vertical offsets (`ObjectOverridePatch`) converted to Sibelius Spaces (`1 Space = 24 EVPUs`, adjusted for staff scaling).
  > 3. Ensure `extract_and_convert()` reliably emits both `<score>.mxl` and a validated `PatchManifest` JSON matching `schemas/patch_schema.py`.
  > 4. Add unit tests in `core-engine/tests/` verifying EVPU-to-Space conversion and Pydantic schema validation.

### Agent 2: Sibelius ManuScript Compiler & Runtime
* **Scope:** `sibelius-runtime/template.plg`, `core-engine/src/manuscript_compiler.py`
* **Prompt:**
  > You are working on the Sibelius ManuScript transpiler in `sibelius-runtime/template.plg` and `core-engine/src/manuscript_compiler.py`. Reference `MakeMusicInc/DoletSibelius` for production ManuScript syntax idioms.
  > 1. Expand `sibelius-runtime/template.plg` so `ApplyMeasureBreaks` and `ApplyObjectOverrides` accurately locate target bars, staves, and objects (`Text`, `Lines`, `Tuplets`) by beat position and text/type matching.
  > 2. Implement `ApplyPageGeometry` in ManuScript to set page size, margins, and staff size from `PageGeometry`.
  > 3. Ensure `manuscript_compiler.py` properly escapes special characters (quotes, backslashes, newlines) in ManuScript strings and outputs UTF-16LE with BOM so Sibelius loads `.plg` files cleanly on both macOS and Windows.
  > 4. Add a compiler test in `core-engine/tests/` that compiles a sample `PatchManifest` JSON into a `.plg` file and asserts valid ManuScript syntax structure.

### Agent 3: Tauri v2 Desktop App & OS Bridge
* **Scope:** `desktop-app/`
* **Prompt:**
  > You are building the cross-platform Tauri v2 desktop wrapper in `desktop-app/`.
  > 1. Complete the Tauri v2 configuration (`src-tauri/Cargo.toml`, `src-tauri/capabilities/default.json`, `package.json`, and `vite.config.ts`) so `npm run tauri build` compiles cleanly with `src/App.tsx` and `src-tauri/src/main.rs`.
  > 2. Verify `src-tauri/src/main.rs` correctly resolves the `f2s-engine` sidecar binary, parses stdout JSON progress events (`started`, `extracted`, `completed`), copies the generated `.plg` into Sibelius's `Plugins/FinaleBridge` directory, and opens the `.mxl` in Sibelius.
  > 3. Enhance `src/App.tsx` with batch folder drag-and-drop support and a live progress log displaying real-time events from the sidecar.

### Agent 4: Visual Regression QA Harness
* **Scope:** `core-engine/src/visual_diff.py`
* **Prompt:**
  > You are building the automated visual QA harness in `core-engine/src/visual_diff.py`.
  > 1. Extend `compare_pdfs()` to generate a side-by-side HTML diff report highlighting bounding-box regions where the patched Sibelius PDF diverges from the ground-truth Finale PDF (`SSIM < 0.95`).
  > 2. Add a CLI command (`f2s-diff --finale ref.pdf --sibelius out.pdf --report diff.html`) so contributors and CI workflows can benchmark layout accuracy across test scores.

---

## 3. Minimal `Cargo.toml` Reference (`desktop-app/src-tauri/Cargo.toml`)

Include this manifest when initializing the Rust backend for Tauri v2:

```toml
[package]
name = "finale2sibelius"
version = "0.1.0"
description = "Layout-preserving Finale (.musx) to Sibelius (.sib) migration bridge"
edition = "2021"

[lib]
name = "finale2sibelius_lib"
crate-type = ["staticlib", "cdylib", "rlib"]

[build-dependencies]
tauri-build = { version = "2", features = [] }

[dependencies]
tauri = { version = "2", features = [] }
tauri-plugin-dialog = "2"
tauri-plugin-shell = "2"
serde = { version = "1", features = ["derive"] }
serde_json = "1"
```

---

## 4. Integration Checkpoints

1. **Checkpoint 1 (CLI End-to-End):** Run `python -m cli convert sample.musx --out-dir ./out --mode hybrid` and confirm both `sample.mxl` and `Patch_sample.plg` are produced with zero schema errors.
2. **Checkpoint 2 (Sibelius Plugin Load):** Drop `Patch_sample.plg` into Sibelius's `Plugins/FinaleBridge/` folder, open `sample.mxl` in Sibelius, run `Plug-ins -> FinaleBridge -> Patch sample`, and verify system breaks and custom offsets apply cleanly.
3. **Checkpoint 3 (Packaged Release):** Tag `v0.1.0` on GitHub to trigger `.github/workflows/release.yml` and verify `.dmg` and `.msi` artifacts build cleanly.

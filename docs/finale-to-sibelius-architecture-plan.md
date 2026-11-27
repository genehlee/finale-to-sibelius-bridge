# Finale (.musx) to Sibelius (.sib) Layout-Preserving Bridge
## Architecture & Agent Delegation Blueprint

### 1. Executive Summary
Standard MusicXML conversion between Finale and Sibelius strips manual coordinate overrides, system/page breaks, and custom markings because Sibelius's Magnetic Layout discards raw positioning data. This project solves that gap by pairing **`jsawruk/finale-file-parser`** (for standalone `.musx` decoding and baseline `.mxl` generation without requiring Finale installed) with a custom **Python-to-ManuScript (`.plg`) compiler** (modeled on **`MakeMusicInc/DoletSibelius`**) packaged inside a cross-platform **Tauri v2 desktop app**.

---

### 2. High-Level System Architecture

```text
[.musx Archive]
     │
     ▼
┌───────────────────────────────────────────────────────────┐
│  Upstream Dependency: finale-file-parser (Python Lib)     │
│  1. Emits baseline .mxl (MusicXML)                        │
│  2. Exposes raw `EnigmaDocument` pointer graph            │
└─────────────────────────────┬─────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────┐
│  Custom Module A: Layout & Coordinate Extractor (Python)  │
│  Queries `EnigmaDocument` for system/page breaks,         │
│  custom text, and EVPU offsets -> converts to Spaces      │
└─────────────────────────────┬─────────────────────────────┘
                              │
                              ▼
                  [Patch_Manifest.json]
                              │
                              ▼
┌───────────────────────────────────────────────────────────┐
│  Custom Module B: ManuScript Transpiler (Python -> .plg)  │
│  (Modeled on MakeMusicInc/DoletSibelius patterns)         │
│  Compiles self-contained `Patch_<Score>.plg`              │
└─────────────────────────────┬─────────────────────────────┘
                              │
                              ▼
┌───────────────────────────────────────────────────────────┐
│  Custom Module C: Tauri v2 Desktop App + OS Bridge        │
│  Bundles Python sidecar, drops .plg into Sibelius Plugins,│
│  and guides/automates 1-click execution in Sibelius       │
└───────────────────────────────────────────────────────────┘
```

---

### 3. Monorepo Structure

```text
finale-to-sibelius-bridge/
├── .github/workflows/release.yml    # Matrix CI/CD for macOS (.dmg) & Windows (.msi)
├── core-engine/
│   ├── pyproject.toml               # Declares dependency on `finale-file-parser`
│   ├── schemas/
│   │   └── patch_schema.py          # Pydantic contract between extractor & compiler
│   └── src/
│       ├── layout_extractor.py      # Queries EnigmaDocument -> .mxl + Patch_Manifest.json
│       ├── manuscript_compiler.py   # Compiles Patch_Manifest.json -> .plg
│       ├── visual_diff.py           # OpenCV/PyMuPDF regression harness
│       └── cli.py                   # Sidecar CLI entrypoint
├── sibelius-runtime/
│   └── template.plg                 # ManuScript runtime (modeled on DoletSibelius)
├── desktop-app/                     # Tauri v2 + React UI
│   ├── src/App.tsx                  # Drag & drop UI + preset toggles
│   └── src-tauri/
│       ├── tauri.conf.json          # Sidecar & bundler configuration
│       └── src/main.rs              # Auto-detects Sibelius Plugins dir & launches .mxl
├── docs/
│   └── finale-to-sibelius-architecture-plan.md
├── CONTRIBUTING.md
└── README.md
```

---

### 4. Work Package Breakdown (For Agent Delegation)

#### Package 1: `EnigmaDocument` Layout Extractor & `.mxl` Wrapper
* **Owner:** Python Backend Engineer
* **Deliverables:** `core-engine/src/layout_extractor.py`, `core-engine/schemas/patch_schema.py`
* **Responsibilities:**
  1. Invoke `finale-file-parser` to emit a clean semantic `.mxl` file.
  2. Traverse `EnigmaDocument` pointer records (`measSpec`, `gfhold`, `ent`, `detail`) to extract system breaks, page breaks, and EVPU coordinate offsets.
  3. Normalize EVPU values to Sibelius **Spaces** (`24 EVPUs = 1 Space` at 100% staff scaling) and serialize `Patch_Manifest.json`.

#### Package 2: ManuScript (`.plg`) Code Generator & Runtime
* **Owner:** Sibelius ManuScript / Transpiler Engineer
* **Deliverables:** `sibelius-runtime/template.plg`, `core-engine/src/manuscript_compiler.py`
* **Responsibilities:**
  1. Maintain a UTF-16 encoded ManuScript runtime template capable of applying `SystemBreak`, `PageBreak`, and `Dx`/`Dy` offsets across bar objects.
  2. Compile `Patch_Manifest.json` into 1-based ManuScript `CreateSparseArray()` definitions according to `strict` or `hybrid` preset rules.

#### Package 3: Cross-Platform Tauri v2 App & OS Bridge
* **Owner:** Full-Stack Desktop Engineer (Rust + React/TypeScript)
* **Deliverables:** `desktop-app/src/App.tsx`, `desktop-app/src-tauri/src/main.rs`, `desktop-app/src-tauri/tauri.conf.json`
* **Responsibilities:**
  1. Bundle the PyInstaller-compiled `f2s-engine` binary as a Tauri sidecar.
  2. Auto-detect Sibelius's user plugin folder across macOS and Windows and write generated `.plg` files into `Plugins/FinaleBridge/`.
  3. Launch the generated `.mxl` directly in Sibelius and display clear post-migration instructions.

#### Package 4: Visual Regression & QA Pipeline
* **Owner:** Computer Vision / QA Engineer
* **Deliverables:** `core-engine/src/visual_diff.py`
* **Responsibilities:** Compare Finale reference PDFs against post-patch Sibelius PDFs at 300 DPI using `PyMuPDF` and OpenCV `SSIM` to surface misaligned measures and tune anchor offset formulas.

#### Package 5: Open-Source CI/CD & GitHub Releases
* **Owner:** DevOps / Release Engineer
* **Deliverables:** `.github/workflows/release.yml`, `README.md`, `CONTRIBUTING.md`
* **Responsibilities:** Automate cross-platform builds and attach `.dmg` and `.msi` installers to GitHub Releases on every `v*` git tag.

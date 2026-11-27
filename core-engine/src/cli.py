import argparse
import json
import sys
from pathlib import Path

from finale_file_parser.errors import FinaleFileError

from layout_extractor import BridgeInputError, extract_from_musx
from manuscript_compiler import compile_manifest_to_plg
from schemas.patch_schema import PatchManifest, PresetMode


def emit_event(stage: str, payload: dict) -> None:
    print(json.dumps({"stage": stage, **payload}), flush=True)


def _fail(message: str, error_type: str) -> int:
    emit_event("error", {"message": message, "error_type": error_type})
    print(message, file=sys.stderr, flush=True)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="f2s-engine")
    parser.add_argument("musx_path", type=Path, help="Path to input .musx score")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for .mxl & manifest")
    parser.add_argument("--plg-out", type=Path, required=True, help="Target path for generated .plg")
    parser.add_argument("--template", type=Path, required=True, help="Path to template.plg")
    parser.add_argument("--preset", choices=["strict", "hybrid"], default="hybrid")
    args = parser.parse_args()

    if not args.musx_path.exists():
        return _fail(f"Input file not found: {args.musx_path}", "FileNotFoundError")

    emit_event("started", {"file": args.musx_path.name, "preset": args.preset})

    try:
        mxl_path, manifest_path = extract_from_musx(
            args.musx_path,
            args.out_dir,
            PresetMode(args.preset),
        )
        emit_event("extracted", {"mxl_path": str(mxl_path), "manifest_path": str(manifest_path)})

        manifest = PatchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        stats = compile_manifest_to_plg(manifest, args.template, args.plg_out)
    except BridgeInputError as exc:
        return _fail(str(exc), exc.error_type)
    except (FileNotFoundError, FinaleFileError, OSError, ValueError) as exc:
        return _fail(str(exc), type(exc).__name__)
    except Exception as exc:
        return _fail(f"Unexpected error converting '{args.musx_path.name}': {exc}", type(exc).__name__)

    emit_event(
        "completed",
        {
            "mxl_path": str(mxl_path),
            "plg_path": stats["plg_path"],
            "breaks_applied": stats["breaks_compiled"],
            "overrides_applied": stats["overrides_compiled"],
            "warnings": manifest.warnings,
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

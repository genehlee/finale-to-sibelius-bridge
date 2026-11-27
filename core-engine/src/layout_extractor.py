import argparse
import json
from pathlib import Path
from typing import List

from schemas.patch_schema import (
    BreakType,
    MeasureBreakPatch,
    ObjectCategory,
    ObjectOverridePatch,
    PageGeometry,
    PatchManifest,
    PresetMode,
    evpu_to_spaces,
)


def extract_from_musx(
    musx_path: Path,
    output_dir: Path,
    preset: PresetMode = PresetMode.HYBRID,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = musx_path.stem
    mxl_out = output_dir / f"{stem}.mxl"
    manifest_out = output_dir / f"{stem}_manifest.json"

    # Integration hook for `jsawruk/finale-file-parser`:
    # When `finale-file-parser` is installed in the environment, replace the fallback
    # block below with direct calls to `FinaleFile` / `EnigmaDocument`:
    #
    #   from finale_parser import FinaleFile
    #   ff = FinaleFile(str(musx_path))
    #   ff.export_musicxml(str(mxl_out))
    #   enigma_doc = ff.enigma_document
    #
    try:
        from finale_parser import FinaleFile  # type: ignore

        ff = FinaleFile(str(musx_path))
        ff.export_musicxml(str(mxl_out))
        enigma_doc = getattr(ff, "enigma_document", None)
    except ImportError:
        enigma_doc = None
        if not mxl_out.exists():
            mxl_out.write_bytes(b"")

    breaks: List[MeasureBreakPatch] = []
    overrides: List[ObjectOverridePatch] = []
    warnings: List[str] = []

    if enigma_doc is not None:
        # Walk EnigmaDocument `measSpec` records for system/page breaks
        for meas_idx, meas_rec in enumerate(getattr(enigma_doc, "measures", []), start=1):
            is_page_break = bool(getattr(meas_rec, "page_break", False))
            is_sys_break = bool(getattr(meas_rec, "system_break", False))
            if is_page_break:
                breaks.append(
                    MeasureBreakPatch(
                        measure_number=meas_idx,
                        break_type=BreakType.PAGE,
                        lock_system=True,
                    )
                )
            elif is_sys_break:
                breaks.append(
                    MeasureBreakPatch(
                        measure_number=meas_idx,
                        break_type=BreakType.SYSTEM,
                        lock_system=True,
                    )
                )

        # Walk EnigmaDocument `detail` / expression tables and convert EVPUs -> Spaces
        for expr in getattr(enigma_doc, "expressions", []):
            dx_evpu = float(getattr(expr, "x_offset_evpu", 0.0))
            dy_evpu = float(getattr(expr, "y_offset_evpu", 0.0))
            staff_scale = float(getattr(expr, "staff_scale_pct", 100.0))
            if dx_evpu != 0.0 or dy_evpu != 0.0:
                overrides.append(
                    ObjectOverridePatch(
                        measure_number=int(getattr(expr, "measure", 1)),
                        staff_index=int(getattr(expr, "staff", 1)),
                        beat_position=float(getattr(expr, "beat", 0.0)),
                        category=ObjectCategory.TECHNIQUE_TEXT,
                        text_match=getattr(expr, "text", None),
                        dx_spaces=evpu_to_spaces(dx_evpu, staff_scale),
                        dy_spaces=evpu_to_spaces(dy_evpu, staff_scale),
                        is_custom_override=bool(getattr(expr, "is_custom", True)),
                    )
                )
    else:
        warnings.append(
            "finale-file-parser not detected in Python env; emitted structural placeholder manifest."
        )

    manifest = PatchManifest(
        source_filename=musx_path.name,
        preset_mode=preset,
        page_geometry=PageGeometry(),
        measure_breaks=breaks,
        object_overrides=overrides,
        warnings=warnings,
    )

    manifest_out.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return mxl_out, manifest_out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extract .mxl and layout manifest from .musx")
    parser.add_argument("musx_file", type=Path)
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("./out"))
    parser.add_argument("--preset", choices=["strict", "hybrid"], default="hybrid")
    args = parser.parse_args()

    mxl_path, json_path = extract_from_musx(
        args.musx_file, args.output_dir, PresetMode(args.preset)
    )
    print(json.dumps({"mxl": str(mxl_path), "manifest": str(json_path)}))

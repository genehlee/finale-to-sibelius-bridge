import argparse
import json
from pathlib import Path
from typing import List

from schemas.patch_schema import (
    BreakType,
    ObjectCategory,
    PatchManifest,
    PresetMode,
)


def _ms_escape(value: str | None) -> str:
    if not value:
        return ""
    return value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ")


def _should_include_override(category: ObjectCategory, is_custom: bool, preset: PresetMode) -> bool:
    if preset == PresetMode.STRICT:
        return True
    if is_custom:
        return True
    return category in {
        ObjectCategory.TECHNIQUE_TEXT,
        ObjectCategory.CUSTOM_LINE,
        ObjectCategory.TUPLET_BRACKET,
        ObjectCategory.REHEARSAL_MARK,
    }


def compile_manifest_to_plg(
    manifest: PatchManifest,
    template_path: Path,
    output_plg_path: Path,
) -> dict:
    template_source = template_path.read_text(encoding="utf-8")

    break_lines: List[str] = ["    breaks = CreateSparseArray();"]
    break_idx = 1
    for brk in manifest.measure_breaks:
        if brk.break_type == BreakType.NONE:
            continue
        b_type = "page" if brk.break_type == BreakType.PAGE else "system"
        break_lines.append(
            f"    breaks[{break_idx}] = '{brk.measure_number}|{b_type}';"
        )
        break_idx += 1

    override_lines: List[str] = ["    overrides = CreateSparseArray();"]
    ov_idx = 1
    for ov in manifest.object_overrides:
        if not _should_include_override(ov.category, ov.is_custom_override, manifest.preset_mode):
            continue
        safe_text = _ms_escape(ov.text_match)
        record = (
            f"{ov.measure_number}|{ov.staff_index}|{ov.beat_position}|"
            f"{ov.category.value}|{safe_text}|{ov.dx_spaces}|{ov.dy_spaces}"
        )
        override_lines.append(f"    overrides[{ov_idx}] = '{record}';")
        ov_idx += 1

    safe_score_name = _ms_escape(Path(manifest.source_filename).stem)
    compiled = (
        template_source
        .replace("{{SCORE_NAME}}", safe_score_name)
        .replace("{{PRESET_MODE}}", manifest.preset_mode.value)
        .replace("{{BREAK_RECORDS_BLOCK}}", "\n".join(break_lines))
        .replace("{{OVERRIDE_RECORDS_BLOCK}}", "\n".join(override_lines))
    )

    output_plg_path.parent.mkdir(parents=True, exist_ok=True)
    # Sibelius ManuScript reliably reads UTF-16LE with BOM across Windows & macOS
    output_plg_path.write_bytes(compiled.encode("utf-16"))

    return {
        "plg_path": str(output_plg_path),
        "breaks_compiled": break_idx - 1,
        "overrides_compiled": ov_idx - 1,
        "preset_mode": manifest.preset_mode.value,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compile PatchManifest JSON to Sibelius .plg")
    parser.add_argument("manifest_json", type=Path)
    parser.add_argument("--template", type=Path, default=Path("../sibelius-runtime/template.plg"))
    parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args()

    raw = json.loads(args.manifest_json.read_text(encoding="utf-8"))
    manifest_obj = PatchManifest.model_validate(raw)
    stats = compile_manifest_to_plg(manifest_obj, args.template, args.output)
    print(json.dumps(stats, indent=2))

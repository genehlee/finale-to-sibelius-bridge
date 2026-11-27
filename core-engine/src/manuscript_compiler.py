import argparse
import codecs
import json
import re
from pathlib import Path
from typing import Dict, List

from schemas.patch_schema import (
    STANDARD_STAFF_SPACES,
    BreakType,
    ObjectCategory,
    PatchManifest,
    PresetMode,
)

SIBELIUS_TICKS_PER_QUARTER = 256.0
SIBELIUS_SU_PER_SPACE = 32.0
_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")


def _ms_escape(value: str | None) -> str:
    if not value:
        return ""
    out: List[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\r":
            if i + 1 < n and value[i + 1] == "\n":
                i += 1
            out.append("\\n")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append(" ")
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "'":
            out.append("\\'")
        elif ord(ch) < 32:
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _ms_string_expr(value: str | None) -> str:
    if not value:
        return "''"
    parts = value.split('"')
    expr_parts: List[str] = []
    for idx, part in enumerate(parts):
        if idx > 0:
            expr_parts.append("Chr(34)")
        escaped = _ms_escape(part)
        if escaped or not expr_parts:
            expr_parts.append(f"'{escaped}'")
    return " & ".join(expr_parts)


def _format_num(value: float) -> str:
    rounded = round(float(value), 4)
    if rounded == int(rounded):
        return f"{int(rounded)}.0"
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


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


def _render_template(template_source: str, replacements: Dict[str, str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        return replacements.get(token, token)

    return _PLACEHOLDER_RE.sub(_replace, template_source)


def compile_manifest_to_plg(
    manifest: PatchManifest,
    template_path: Path,
    output_plg_path: Path,
) -> dict:
    template_source = template_path.read_text(encoding="utf-8")

    break_lines: List[str] = [
        "        breakBars = CreateSparseArray();",
        "        breakTypes = CreateSparseArray();",
        "        breakLocks = CreateSparseArray();",
    ]
    break_idx = 0
    for brk in manifest.measure_breaks:
        if brk.break_type == BreakType.NONE:
            continue
        b_type = "page" if brk.break_type == BreakType.PAGE else "system"
        lock_bool = "True" if brk.lock_system else "False"
        break_lines.append(f"        breakBars[{break_idx}] = {brk.measure_number};")
        break_lines.append(f"        breakTypes[{break_idx}] = '{b_type}';")
        break_lines.append(f"        breakLocks[{break_idx}] = {lock_bool};")
        break_idx += 1

    override_lines: List[str] = [
        "        ovBars = CreateSparseArray();",
        "        ovStaves = CreateSparseArray();",
        "        ovVoices = CreateSparseArray();",
        "        ovPositions = CreateSparseArray();",
        "        ovEndBars = CreateSparseArray();",
        "        ovEndPositions = CreateSparseArray();",
        "        ovCategories = CreateSparseArray();",
        "        ovTexts = CreateSparseArray();",
        "        ovDxSu = CreateSparseArray();",
        "        ovDySu = CreateSparseArray();",
        "        ovRhDxSu = CreateSparseArray();",
        "        ovRhDySu = CreateSparseArray();",
    ]
    ov_idx = 0
    for ov in manifest.object_overrides:
        if not _should_include_override(ov.category, ov.is_custom_override, manifest.preset_mode):
            continue
        pos_ticks = int(round(ov.beat_position * SIBELIUS_TICKS_PER_QUARTER))
        end_bar = ov.end_measure_number if ov.end_measure_number is not None else 0
        end_pos_ticks = (
            int(round(ov.end_beat_position * SIBELIUS_TICKS_PER_QUARTER))
            if ov.end_beat_position is not None
            else -1
        )
        dx_su = int(round(ov.dx_spaces * SIBELIUS_SU_PER_SPACE))
        dy_su = int(round(ov.dy_spaces * SIBELIUS_SU_PER_SPACE))
        rh_dx_su = int(round(ov.rh_dx_spaces * SIBELIUS_SU_PER_SPACE))
        rh_dy_su = int(round(ov.rh_dy_spaces * SIBELIUS_SU_PER_SPACE))
        text_expr = _ms_string_expr(ov.text_match)
        override_lines.append(f"        ovBars[{ov_idx}] = {ov.measure_number};")
        override_lines.append(f"        ovStaves[{ov_idx}] = {ov.staff_index};")
        override_lines.append(f"        ovVoices[{ov_idx}] = {ov.voice_index};")
        override_lines.append(f"        ovPositions[{ov_idx}] = {pos_ticks};")
        override_lines.append(f"        ovEndBars[{ov_idx}] = {end_bar};")
        override_lines.append(f"        ovEndPositions[{ov_idx}] = {end_pos_ticks};")
        override_lines.append(f"        ovCategories[{ov_idx}] = '{ov.category.value}';")
        override_lines.append(f"        ovTexts[{ov_idx}] = {text_expr};")
        override_lines.append(f"        ovDxSu[{ov_idx}] = {dx_su};")
        override_lines.append(f"        ovDySu[{ov_idx}] = {dy_su};")
        override_lines.append(f"        ovRhDxSu[{ov_idx}] = {rh_dx_su};")
        override_lines.append(f"        ovRhDySu[{ov_idx}] = {rh_dy_su};")
        ov_idx += 1

    geom = manifest.page_geometry
    space_mm = geom.staff_size_mm / STANDARD_STAFF_SPACES if geom.staff_size_mm > 0 else 1.75
    right_page_left_mm = (
        geom.right_page_left_margin_spaces * space_mm
        if geom.right_page_left_margin_spaces is not None
        else -1.0
    )
    right_page_right_mm = (
        geom.right_page_right_margin_spaces * space_mm
        if geom.right_page_right_margin_spaces is not None
        else -1.0
    )
    first_indent_mm = (
        geom.first_system_indent_mm
        if geom.first_system_indent_mm is not None
        else -1.0
    )
    sub_indent_mm = (
        geom.subsequent_system_indent_mm
        if geom.subsequent_system_indent_mm is not None
        else -1.0
    )
    stave_spaces = (
        geom.spaces_between_staves
        if geom.spaces_between_staves is not None
        else -1.0
    )
    system_spaces = (
        geom.spaces_between_systems
        if geom.spaces_between_systems is not None
        else -1.0
    )
    replacements = {
        "{{SCORE_NAME_EXPR}}": _ms_string_expr(Path(manifest.source_filename).stem),
        "{{PRESET_MODE_EXPR}}": _ms_string_expr(manifest.preset_mode.value),
        "{{STRICT_MODE_BOOL}}": "True" if manifest.preset_mode == PresetMode.STRICT else "False",
        "{{PAGE_WIDTH_MM}}": _format_num(geom.page_width_mm),
        "{{PAGE_HEIGHT_MM}}": _format_num(geom.page_height_mm),
        "{{STAFF_SIZE_MM}}": _format_num(geom.staff_size_mm),
        "{{TOP_MARGIN_MM}}": _format_num(geom.top_margin_spaces * space_mm),
        "{{BOTTOM_MARGIN_MM}}": _format_num(geom.bottom_margin_spaces * space_mm),
        "{{LEFT_MARGIN_MM}}": _format_num(geom.left_margin_spaces * space_mm),
        "{{RIGHT_MARGIN_MM}}": _format_num(geom.right_margin_spaces * space_mm),
        "{{RIGHT_PAGE_LEFT_MARGIN_MM}}": _format_num(right_page_left_mm),
        "{{RIGHT_PAGE_RIGHT_MARGIN_MM}}": _format_num(right_page_right_mm),
        "{{FIRST_SYSTEM_INDENT_MM}}": _format_num(first_indent_mm),
        "{{SUBSEQUENT_SYSTEM_INDENT_MM}}": _format_num(sub_indent_mm),
        "{{SPACES_BETWEEN_STAVES}}": _format_num(stave_spaces),
        "{{SPACES_BETWEEN_SYSTEMS}}": _format_num(system_spaces),
        "{{BREAK_RECORDS_BLOCK}}": "\n".join(break_lines),
        "{{OVERRIDE_RECORDS_BLOCK}}": "\n".join(override_lines),
    }

    compiled = _render_template(template_source, replacements)

    output_plg_path.parent.mkdir(parents=True, exist_ok=True)
    output_plg_path.write_bytes(codecs.BOM_UTF16_LE + compiled.encode("utf-16-le"))

    return {
        "plg_path": str(output_plg_path),
        "breaks_compiled": break_idx,
        "overrides_compiled": ov_idx,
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

import codecs
import json
import re
import subprocess
import sys
from pathlib import Path

from manuscript_compiler import compile_manifest_to_plg
from schemas.patch_schema import (
    BreakType,
    MeasureBreakPatch,
    ObjectCategory,
    ObjectOverridePatch,
    PageGeometry,
    PatchManifest,
    PresetMode,
)
from tests.fixture_factory import generate_sample_musx

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = REPO_ROOT / "sibelius-runtime" / "template.plg"


def _parse_plg_methods(plg_text: str) -> dict[str, str]:
    stripped = plg_text.strip()
    assert stripped.startswith("{") and stripped.endswith("}")
    inner = stripped[1:-1]

    methods: dict[str, str] = {}
    i = 0
    n = len(inner)
    while i < n:
        while i < n and inner[i].isspace():
            i += 1
        if i >= n:
            break
        name_match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", inner[i:])
        assert name_match is not None, f"Expected method name at: {inner[i:i + 40]!r}"
        name = name_match.group(0)
        i += len(name)
        while i < n and inner[i].isspace():
            i += 1
        assert i < n and inner[i] == '"', f"Expected opening quote for {name}"
        i += 1
        body_start = i
        while i < n and inner[i] != '"':
            i += 1
        assert i < n and inner[i] == '"', f"Unterminated method body for {name}"
        body = inner[body_start:i]
        i += 1
        methods[name] = body
    return methods


def _assert_balanced_braces(code: str) -> None:
    depth = 0
    in_single_quote = False
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if in_single_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                in_single_quote = False
        else:
            if ch == "'":
                in_single_quote = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                assert depth >= 0
        i += 1
    assert not in_single_quote
    assert depth == 0


def _sample_manifest(preset: PresetMode = PresetMode.STRICT) -> PatchManifest:
    return PatchManifest(
        source_filename="Symphony No. 1.musx",
        preset_mode=preset,
        page_geometry=PageGeometry(
            page_width_mm=215.9,
            page_height_mm=279.4,
            staff_size_mm=8.0,
            top_margin_spaces=6.0,
            bottom_margin_spaces=5.0,
            left_margin_spaces=4.5,
            right_margin_spaces=4.0,
            right_page_left_margin_spaces=6.0,
            right_page_right_margin_spaces=4.0,
            first_system_indent_mm=12.7,
            subsequent_system_indent_mm=2.5,
            spaces_between_staves=9.0,
            spaces_between_systems=10.5,
        ),
        measure_breaks=[
            MeasureBreakPatch(measure_number=2, break_type=BreakType.NONE, lock_system=False),
            MeasureBreakPatch(measure_number=4, break_type=BreakType.SYSTEM, lock_system=True),
            MeasureBreakPatch(measure_number=8, break_type=BreakType.SYSTEM, lock_system=False),
            MeasureBreakPatch(measure_number=12, break_type=BreakType.PAGE, lock_system=False),
        ],
        object_overrides=[
            ObjectOverridePatch(
                measure_number=1,
                staff_index=1,
                voice_index=1,
                beat_position=1.5,
                category=ObjectCategory.DYNAMIC,
                text_match="ff",
                dx_spaces=1.25,
                dy_spaces=-2.5,
                is_custom_override=False,
            ),
            ObjectOverridePatch(
                measure_number=2,
                staff_index=1,
                voice_index=2,
                beat_position=0.0,
                category=ObjectCategory.TECHNIQUE_TEXT,
                text_match="pizz.",
                dx_spaces=0.5,
                dy_spaces=1.0,
                is_custom_override=False,
            ),
            ObjectOverridePatch(
                measure_number=3,
                staff_index=1,
                voice_index=1,
                beat_position=0.0,
                category=ObjectCategory.REHEARSAL_MARK,
                text_match="A",
                dx_spaces=0.0,
                dy_spaces=1.5,
                is_custom_override=False,
            ),
            ObjectOverridePatch(
                measure_number=4,
                staff_index=2,
                voice_index=1,
                beat_position=2.0,
                end_measure_number=5,
                end_beat_position=1.5,
                category=ObjectCategory.HAIRPIN,
                text_match=None,
                dx_spaces=-1.0,
                dy_spaces=-1.5,
                rh_dx_spaces=0.5,
                rh_dy_spaces=-0.25,
                is_custom_override=True,
            ),
            ObjectOverridePatch(
                measure_number=5,
                staff_index=2,
                voice_index=1,
                beat_position=0.5,
                category=ObjectCategory.SLUR,
                text_match=None,
                dx_spaces=0.25,
                dy_spaces=0.75,
                is_custom_override=False,
            ),
            ObjectOverridePatch(
                measure_number=6,
                staff_index=1,
                voice_index=1,
                beat_position=3.0,
                category=ObjectCategory.CUSTOM_LINE,
                text_match=None,
                dx_spaces=2.0,
                dy_spaces=3.0,
                is_custom_override=False,
            ),
            ObjectOverridePatch(
                measure_number=7,
                staff_index=1,
                voice_index=3,
                beat_position=1.0,
                category=ObjectCategory.TUPLET_BRACKET,
                text_match=None,
                dx_spaces=-0.5,
                dy_spaces=2.0,
                is_custom_override=False,
            ),
        ],
    )


def test_compile_manifest_generates_valid_utf16le_plg(tmp_path: Path) -> None:
    manifest = _sample_manifest(PresetMode.STRICT)
    manifest_json = tmp_path / "sample_manifest.json"
    manifest_json.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    loaded = PatchManifest.model_validate_json(manifest_json.read_text(encoding="utf-8"))
    plg_out = tmp_path / "patch.plg"
    stats = compile_manifest_to_plg(loaded, TEMPLATE_PATH, plg_out)

    assert stats["plg_path"] == str(plg_out)
    assert stats["breaks_compiled"] == 3
    assert stats["overrides_compiled"] == 7
    assert stats["preset_mode"] == "strict"

    raw_bytes = plg_out.read_bytes()
    assert raw_bytes.startswith(codecs.BOM_UTF16_LE)
    plg_text = raw_bytes[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le")

    assert "{{" not in plg_text
    assert "}}" not in plg_text
    assert "PageBreak" not in plg_text
    assert "SystemBreak" not in plg_text

    methods = _parse_plg_methods(plg_text)
    expected_methods = {
        "Initialize",
        "Run",
        "ApplyPageGeometry",
        "ApplyMeasureBreaks",
        "ApplyObjectOverrides",
        "ApplyOverrideInBar",
        "MatchesCategory",
        "MatchesVoice",
        "MatchesText",
        "MatchesStyleHint",
        "HasPrefix",
        "AbsDiff",
    }
    assert expected_methods.issubset(methods.keys())
    for body in methods.values():
        assert '"' not in body
        _assert_balanced_braces(body)

    geom_body = methods["ApplyPageGeometry"]
    assert "setup = score.DocumentSetup;" in geom_body
    assert "setup.Units = DocumentSetupUnitsmm;" in geom_body
    assert "pageWidthMm = 215.9;" in geom_body
    assert "pageHeightMm = 279.4;" in geom_body
    assert "staffSizeMm = 8.0;" in geom_body
    assert "rightPageLeftMm = 12.0;" in geom_body
    assert "rightPageRightMm = 8.0;" in geom_body
    assert "firstIndentMm = 12.7;" in geom_body
    assert "subIndentMm = 2.5;" in geom_body
    assert "staveSpaces = 9.0;" in geom_body
    assert "score.EngravingRules.SpacesBetweenStaves = staveSpaces;" in geom_body
    assert "sysSpaces = 10.5;" in geom_body
    assert "score.EngravingRules.SpacesBetweenSystems = sysSpaces;" in geom_body
    assert "topMarginMm = 12.0;" in geom_body
    assert "bottomMarginMm = 10.0;" in geom_body
    assert "leftMarginMm = 9.0;" in geom_body
    assert "rightMarginMm = 8.0;" in geom_body

    breaks_body = methods["ApplyMeasureBreaks"]
    assert "breakBars[0] = 4;" in breaks_body
    assert "breakTypes[0] = 'system';" in breaks_body
    assert "breakLocks[0] = True;" in breaks_body
    assert "breakBars[1] = 8;" in breaks_body
    assert "breakLocks[1] = False;" in breaks_body
    assert "breakBars[2] = 12;" in breaks_body
    assert "breakTypes[2] = 'page';" in breaks_body
    assert "bar.BreakType = EndOfPage;" in breaks_body
    assert "bar.BreakType = EndOfSystem;" in breaks_body
    assert "bar.BreakType = EndOfSystemOrPage;" in breaks_body

    ov_body = methods["ApplyObjectOverrides"]
    assert "strictMode = True;" in ov_body
    assert "ovPositions[0] = 384;" in ov_body
    assert "ovDxSu[0] = 40;" in ov_body
    assert "ovDySu[0] = -80;" in ov_body
    assert "ovCategories[3] = 'hairpin';" in ov_body
    assert "ovEndBars[3] = 5;" in ov_body
    assert "ovEndPositions[3] = 384;" in ov_body
    assert "ovRhDxSu[3] = 16;" in ov_body
    assert "ovRhDySu[3] = -8;" in ov_body
    assert "ovCategories[4] = 'slur';" in ov_body
    assert "ovCategories[5] = 'custom_line';" in ov_body
    assert "ovCategories[6] = 'tuplet_bracket';" in ov_body
    assert "ovVoices[6] = 3;" in ov_body
    assert "claimed = CreateSparseArray();" in ov_body
    assert "unmatched" in ov_body
    assert "MatchesLineEnd" in methods
    assert "bestObj.RhDx =" in methods["ApplyOverrideInBar"]

    run_body = methods["Run"]
    assert "ContainsText(score.OtherInformation, markerPrefix)" in run_body
    assert "score.OtherInformation =" in run_body
    assert "Breaks:" in run_body
    assert "Overrides:" in run_body
    assert "IsClaimed" in methods
    assert "ContainsText" in methods


def test_hybrid_preset_filters_non_custom_dynamic_and_slur(tmp_path: Path) -> None:
    manifest = _sample_manifest(PresetMode.HYBRID)
    plg_out = tmp_path / "hybrid.plg"
    stats = compile_manifest_to_plg(manifest, TEMPLATE_PATH, plg_out)

    assert stats["overrides_compiled"] == 5
    assert stats["preset_mode"] == "hybrid"

    plg_text = plg_out.read_bytes()[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le")
    methods = _parse_plg_methods(plg_text)
    ov_body = methods["ApplyObjectOverrides"]
    assert "strictMode = False;" in ov_body
    assert "'dynamic'" not in ov_body.split("strictMode = False;")[0]
    assert "'slur'" not in ov_body.split("strictMode = False;")[0]
    assert "'hairpin'" in ov_body.split("strictMode = False;")[0]
    assert "'technique_text'" in ov_body.split("strictMode = False;")[0]
    assert "'rehearsal_mark'" in ov_body.split("strictMode = False;")[0]
    assert "'custom_line'" in ov_body.split("strictMode = False;")[0]
    assert "'tuplet_bracket'" in ov_body.split("strictMode = False;")[0]


def test_escaping_quotes_backslashes_controls_and_no_placeholder_injection(tmp_path: Path) -> None:
    tricky_name = 'Score "A" \'B\' {{BREAK_RECORDS_BLOCK}}.musx'
    tricky_text = 'molto "espr."\r\ncon \\ \'fuoco\'\t{{PRESET_MODE_EXPR}}|x\x07'
    manifest = PatchManifest(
        source_filename=tricky_name,
        preset_mode=PresetMode.STRICT,
        measure_breaks=[
            MeasureBreakPatch(measure_number=3, break_type=BreakType.PAGE, lock_system=False),
        ],
        object_overrides=[
            ObjectOverridePatch(
                measure_number=1,
                staff_index=1,
                voice_index=1,
                beat_position=0.0,
                category=ObjectCategory.EXPRESSION_TEXT,
                text_match=tricky_text,
                dx_spaces=0.5,
                dy_spaces=-0.5,
                is_custom_override=True,
            ),
        ],
    )

    plg_out = tmp_path / "escaped.plg"
    compile_manifest_to_plg(manifest, TEMPLATE_PATH, plg_out)
    plg_text = plg_out.read_bytes()[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le")

    methods = _parse_plg_methods(plg_text)
    for body in methods.values():
        assert '"' not in body
        assert "\r" not in body
        assert "\x07" not in body
        _assert_balanced_braces(body)

    init_body = methods["Initialize"]
    assert "Chr(34)" in init_body
    assert "\\'B\\'" in init_body
    assert "{{BREAK_RECORDS_BLOCK}}" in init_body
    assert "breakBars = CreateSparseArray();" not in init_body

    ov_body = methods["ApplyObjectOverrides"]
    assert "Chr(34)" in ov_body
    assert "\\n" in ov_body
    assert "\\\\" in ov_body
    assert "\\'fuoco\\'" in ov_body
    assert "{{PRESET_MODE_EXPR}}|x " in ov_body


def test_cli_end_to_end_with_synthetic_musx_fixture(tmp_path: Path) -> None:
    musx_path = generate_sample_musx(tmp_path / "synthetic_cli.musx")
    out_dir = tmp_path / "out"
    plg_out = tmp_path / "out" / "synthetic_cli.plg"

    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "core-engine" / "src" / "cli.py"),
            str(musx_path),
            "--out-dir",
            str(out_dir),
            "--plg-out",
            str(plg_out),
            "--template",
            str(TEMPLATE_PATH),
            "--preset",
            "strict",
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    events = [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]
    completed = next(e for e in events if e["stage"] == "completed")
    assert Path(completed["mxl_path"]).exists()
    assert Path(completed["plg_path"]) == plg_out
    assert plg_out.exists()
    assert completed["breaks_applied"] == 2
    assert completed["overrides_applied"] == 6

    raw_bytes = plg_out.read_bytes()
    assert raw_bytes.startswith(codecs.BOM_UTF16_LE)
    plg_text = raw_bytes[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le")
    methods = _parse_plg_methods(plg_text)
    for body in methods.values():
        assert '"' not in body
        _assert_balanced_braces(body)

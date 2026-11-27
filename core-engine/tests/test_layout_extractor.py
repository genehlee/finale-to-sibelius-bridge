import gzip
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from finale_file_parser.container.musx import MIMETYPE_NAME, MIMETYPE_VALUE, SCORE_NAME
from finale_file_parser.enigma.crypt import decrypt
from finale_file_parser.enigma.document import parse_enigma
from pydantic import ValidationError

from layout_extractor import (
    MXL_MIMETYPE,
    BridgeInputError,
    extract_and_convert,
    extract_from_musx,
    extract_manifest_from_document,
)
from schemas.patch_schema import (
    BreakType,
    ObjectCategory,
    PatchManifest,
    PresetMode,
    evpu_to_mm,
    evpu_to_spaces,
)
from tests.fixture_factory import SAMPLE_ENIGMA_XML, generate_sample_musx, write_musx_from_xml


def test_unit_conversions() -> None:
    assert evpu_to_spaces(24.0, 100.0) == 1.0
    assert evpu_to_spaces(-48.0, 100.0) == -2.0
    assert evpu_to_spaces(24.0, 50.0) == 2.0
    assert evpu_to_spaces(24.0, 0.0) == 1.0
    assert evpu_to_mm(288.0) == 25.4
    assert evpu_to_mm(2448.0) == 215.9
    assert evpu_to_mm(3168.0) == 279.4


def test_extract_manifest_from_document_geometry_breaks_and_overrides() -> None:
    doc = parse_enigma(SAMPLE_ENIGMA_XML.encode("utf-8"))
    manifest = extract_manifest_from_document(doc, "sample.musx", preset=PresetMode.STRICT)

    assert manifest.source_filename == "sample.musx"
    assert manifest.preset_mode == PresetMode.STRICT
    assert manifest.warnings == []

    geom = manifest.page_geometry
    assert geom.page_width_mm == 215.9
    assert geom.page_height_mm == 279.4
    assert geom.staff_size_mm == round((96.0 / (288.0 / 25.4)), 4)
    assert geom.top_margin_spaces == 6.0
    assert geom.bottom_margin_spaces == 6.0
    assert geom.left_margin_spaces == 6.0
    assert geom.right_margin_spaces == 6.0

    breaks = {(b.measure_number, b.break_type, b.lock_system) for b in manifest.measure_breaks}
    assert (2, BreakType.SYSTEM, True) in breaks
    assert (4, BreakType.PAGE, False) in breaks
    assert len(breaks) == 2

    overrides = manifest.object_overrides
    dyn = next(o for o in overrides if o.category == ObjectCategory.DYNAMIC)
    assert dyn.measure_number == 1
    assert dyn.staff_index == 1
    assert dyn.voice_index == 1
    assert dyn.beat_position == 1.0
    assert dyn.text_match == "f"
    assert dyn.dx_spaces == 2.0
    assert dyn.dy_spaces == -4.0
    assert dyn.is_custom_override is True

    tech = next(o for o in overrides if o.category == ObjectCategory.TECHNIQUE_TEXT)
    assert tech.measure_number == 2
    assert tech.text_match == "pizz."
    assert tech.dx_spaces == 1.0
    assert tech.dy_spaces == 3.0

    reh = next(o for o in overrides if o.category == ObjectCategory.REHEARSAL_MARK)
    assert reh.measure_number == 3
    assert reh.staff_index == 1
    assert reh.text_match == "A"
    assert reh.dx_spaces == 0.0
    assert reh.dy_spaces == 1.25

    hairpin = next(o for o in overrides if o.category == ObjectCategory.HAIRPIN)
    assert hairpin.measure_number == 1
    assert hairpin.beat_position == 2.0
    assert hairpin.dx_spaces == 2.0
    assert hairpin.dy_spaces == -2.0

    slurs = [o for o in overrides if o.category == ObjectCategory.SLUR]
    assert len(slurs) == 1
    assert slurs[0].measure_number == 1
    assert slurs[0].beat_position == 1.0
    assert slurs[0].dx_spaces == -1.0
    assert slurs[0].dy_spaces == 2.0

    tuplet = next(o for o in overrides if o.category == ObjectCategory.TUPLET_BRACKET)
    assert tuplet.measure_number == 2
    assert tuplet.beat_position == 0.0
    assert tuplet.dx_spaces == 1.0
    assert tuplet.dy_spaces == 3.0


def test_extract_and_convert_real_musx_integration(tmp_path: Path) -> None:
    musx_path = generate_sample_musx(tmp_path / "sample.musx")
    out_dir = tmp_path / "out"

    mxl_path, manifest_path = extract_and_convert(musx_path, out_dir, preset=PresetMode.HYBRID)

    assert mxl_path.exists()
    assert mxl_path.stat().st_size > 0
    assert manifest_path.exists()

    with zipfile.ZipFile(mxl_path, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert infos[0].extra == b""
        assert zf.read("mimetype") == MXL_MIMETYPE

        container_xml = zf.read("META-INF/container.xml")
        container_root = ET.fromstring(container_xml)
        rootfile = container_root.find("./rootfiles/rootfile")
        assert rootfile is not None
        full_path = rootfile.attrib["full-path"]
        assert full_path == "sample.musicxml"

        score_xml = zf.read(full_path)
        score_root = ET.fromstring(score_xml)
        assert score_root.tag == "score-partwise"
        parts = score_root.findall("./part")
        assert len(parts) == 1
        assert len(parts[0].findall("./measure")) == 6

    manifest = PatchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    assert manifest.source_filename == "sample.musx"
    assert manifest.preset_mode == PresetMode.HYBRID
    assert len(manifest.measure_breaks) == 2
    assert len(manifest.object_overrides) == 6


@pytest.mark.parametrize("field", ["measure_number", "staff_index", "voice_index"])
def test_manifest_rejects_invalid_object_indices(field: str) -> None:
    doc = parse_enigma(SAMPLE_ENIGMA_XML.encode("utf-8"))
    manifest = extract_manifest_from_document(doc, "sample.musx").model_dump()
    manifest["object_overrides"][0][field] = 0

    with pytest.raises(ValidationError, match=field):
        PatchManifest.model_validate(manifest)


def test_extract_from_musx_alias_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        extract_from_musx(tmp_path / "missing.musx", tmp_path / "out")

    musx_path = generate_sample_musx(tmp_path / "alias & score.musx")
    mxl_path, manifest_path = extract_from_musx(musx_path, tmp_path / "out")
    assert mxl_path.name == "alias & score.mxl"
    assert manifest_path.name == "alias & score_manifest.json"
    with zipfile.ZipFile(mxl_path) as archive:
        container = ET.fromstring(archive.read("META-INF/container.xml"))
        rootfile = container.find("./rootfiles/rootfile")
        assert rootfile is not None
        assert rootfile.attrib["full-path"] == "alias & score.musicxml"
        assert rootfile.attrib["full-path"] in archive.namelist()


def test_missing_page_geometry_emits_warning_and_defaults(tmp_path: Path) -> None:
    minimal_xml = """<?xml version="1.0" encoding="UTF-8"?>
<finale version="27.4">
  <others>
    <instUsed cmper="0" inci="0"><inst>1</inst></instUsed>
    <staffSpec cmper="1"><defaultClef>0</defaultClef></staffSpec>
    <measSpec cmper="1"><beats>4</beats><divbeat>1024</divbeat></measSpec>
    <frameSpec cmper="1" inci="0"><startEntry>1</startEntry><endEntry>1</endEntry></frameSpec>
  </others>
  <details>
    <gfhold cmper1="1" cmper2="1"><clefID>0</clefID><frame1>1</frame1></gfhold>
  </details>
  <entries>
    <entry entnum="1" prev="0" next="0">
      <dura>4096</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1"><harmLev>0</harmLev><harmAlt>0</harmAlt><isValid/></note>
    </entry>
  </entries>
</finale>
"""
    musx_path = write_musx_from_xml(minimal_xml, tmp_path / "minimal.musx")
    mxl_path, manifest_path = extract_and_convert(musx_path, tmp_path / "out")
    assert zipfile.is_zipfile(mxl_path)
    manifest = PatchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    assert manifest.page_geometry.page_width_mm == 210.0
    assert manifest.page_geometry.page_height_mm == 297.0
    assert any("Page geometry records absent" in w for w in manifest.warnings)


def _write_metadata_only_musx(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        mt_info = zipfile.ZipInfo(MIMETYPE_NAME)
        mt_info.compress_type = zipfile.ZIP_STORED
        mt_info.extra = b""
        zf.writestr(mt_info, MIMETYPE_VALUE)
        zf.writestr("NotationMetadata.xml", "<metadata version=\"18.0\"/>")
    return path


def _write_corrupt_score_musx(path: Path, raw_score_bytes: bytes) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        mt_info = zipfile.ZipInfo(MIMETYPE_NAME)
        mt_info.compress_type = zipfile.ZIP_STORED
        mt_info.extra = b""
        zf.writestr(mt_info, MIMETYPE_VALUE)
        zf.writestr(SCORE_NAME, raw_score_bytes, compress_type=zipfile.ZIP_DEFLATED)
    return path


def _run_cli(musx_path: Path, out_dir: Path) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[2]
    return subprocess.run(
        [
            sys.executable,
            str(repo_root / "core-engine" / "src" / "cli.py"),
            str(musx_path),
            "--out-dir",
            str(out_dir),
            "--plg-out",
            str(out_dir / f"Patch_{musx_path.stem}.plg"),
            "--template",
            str(repo_root / "sibelius-runtime" / "template.plg"),
            "--preset",
            "hybrid",
        ],
        capture_output=True,
        text=True,
    )


def test_corrupt_and_metadata_only_musx_raise_friendly_errors(tmp_path: Path) -> None:
    meta_only = _write_metadata_only_musx(tmp_path / "meta.musx")
    with pytest.raises(BridgeInputError, match="missing 'score.dat'"):
        extract_and_convert(meta_only, tmp_path / "out_meta")

    bad_payload = _write_corrupt_score_musx(
        tmp_path / "bad_payload.musx", decrypt(b"FINALE-FIXTURE-SYNTHETIC-PAYLOAD")
    )
    with pytest.raises(BridgeInputError, match="not a valid encrypted Finale score"):
        extract_and_convert(bad_payload, tmp_path / "out_bad")

    truncated_gz = gzip.compress(b"<finale/>")[:10]
    truncated = _write_corrupt_score_musx(tmp_path / "truncated.musx", decrypt(truncated_gz))
    with pytest.raises(BridgeInputError, match="truncated or failed to decompress"):
        extract_and_convert(truncated, tmp_path / "out_trunc")

    not_zip = tmp_path / "not_a_zip.musx"
    not_zip.write_text("not a zip archive", encoding="utf-8")
    with pytest.raises(BridgeInputError, match="not a valid Finale .musx archive"):
        extract_and_convert(not_zip, tmp_path / "out_notzip")

    bad_xml = write_musx_from_xml("<notFinale/>", tmp_path / "bad_xml.musx")
    with pytest.raises(BridgeInputError, match="malformed EnigmaXML"):
        extract_and_convert(bad_xml, tmp_path / "out_badxml")

    folder = tmp_path / "dir.musx"
    folder.mkdir()
    with pytest.raises(BridgeInputError, match="directory"):
        extract_and_convert(folder, tmp_path / "out_dir")


@pytest.mark.parametrize(
    ("case", "expected_fragment"),
    [
        ("metadata_only", "missing 'score.dat'"),
        ("bad_score", "not a valid encrypted Finale score"),
        ("not_zip", "not a valid Finale .musx archive"),
        ("missing", "Input file not found"),
    ],
)
def test_cli_reports_structured_json_error_without_traceback(
    tmp_path: Path, case: str, expected_fragment: str
) -> None:
    if case == "metadata_only":
        target = _write_metadata_only_musx(tmp_path / "meta_cli.musx")
    elif case == "bad_score":
        target = _write_corrupt_score_musx(
            tmp_path / "bad_cli.musx", decrypt(b"NON-GZIP-SCORE-BYTES")
        )
    elif case == "not_zip":
        target = tmp_path / "plain_cli.musx"
        target.write_text("plain text", encoding="utf-8")
    else:
        target = tmp_path / "does_not_exist.musx"

    res = _run_cli(target, tmp_path / f"out_{case}")
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert expected_fragment in res.stderr

    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    err_events = [e for e in events if e.get("stage") == "error"]
    assert len(err_events) == 1
    assert expected_fragment in err_events[0]["message"]
    assert err_events[0].get("error_type")


def test_enigma_normalization_handles_real_world_quirks_with_warnings(tmp_path: Path) -> None:
    quirky_xml = """<?xml version="1.0" encoding="UTF-8"?>
<finale version="27.4">
  <others>
    <instUsed cmper="0" inci="0"><inst>1</inst></instUsed>
    <staffSpec cmper="1"><defaultClef>0</defaultClef></staffSpec>
    <measSpec cmper="1">
      <beats>4</beats>
      <divbeat>1024</divbeat>
      <keySig><keyless/></keySig>
    </measSpec>
    <measSpec cmper="2">
      <beats>4</beats>
      <divbeat>1024</divbeat>
      <keySig><key>515</key></keySig>
    </measSpec>
    <frameSpec cmper="1" inci="0"><startEntry>1</startEntry><endEntry>1</endEntry></frameSpec>
    <frameSpec cmper="2" inci="0"><startEntry>2</startEntry><endEntry>2</endEntry></frameSpec>
    <frameSpec cmper="99" inci="0"><startEntry>99</startEntry><endEntry>99</endEntry></frameSpec>
  </others>
  <details>
    <gfhold cmper1="1" cmper2="1"><clefID>0</clefID><frame1>1</frame1></gfhold>
    <gfhold cmper1="1" cmper2="2"><clefID>0</clefID><frame1>2</frame1></gfhold>
    <gfhold cmper1="32767" cmper2="5"><clefID>0</clefID><frame1>99</frame1></gfhold>
    <tupletDef entnum="2" inci="0">
      <symbolicNum>1</symbolicNum>
      <symbolicDur>512</symbolicDur>
      <refDur>512</refDur>
    </tupletDef>
  </details>
  <entries>
    <entry entnum="1" prev="0" next="0">
      <dura>4096</dura><numNotes>1</numNotes><isValid/><isNote/>
      <note id="1"><harmLev>0</harmLev><harmAlt>0</harmAlt><isValid/></note>
    </entry>
    <entry entnum="2" prev="0" next="0">
      <dura>4096</dura><numNotes>1</numNotes><isValid/><isNote/><tupletStart/>
      <note id="1"><harmLev>2</harmLev><harmAlt>0</harmAlt><isValid/></note>
    </entry>
    <entry entnum="46" prev="0" next="47">
      <dura>2048</dura><numNotes>0</numNotes><isValid/><floatRest/>
    </entry>
    <entry entnum="47" prev="46" next="1">
      <dura>2048</dura><numNotes>0</numNotes><isValid/><floatRest/>
    </entry>
    <entry entnum="99" prev="0" next="0">
      <dura>4096</dura><numNotes>1</numNotes><isValid/><isNote/>
      <note id="1"><harmLev>0</harmLev><harmAlt>0</harmAlt><isValid/></note>
    </entry>
  </entries>
</finale>
"""
    musx_path = write_musx_from_xml(quirky_xml, tmp_path / "quirky.musx")
    mxl_path, manifest_path = extract_and_convert(musx_path, tmp_path / "out")

    assert zipfile.is_zipfile(mxl_path)
    manifest = PatchManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    joined = "\n".join(manifest.warnings)
    assert "Normalized keyless signature(s) to C major in measure(s): 1" in joined
    assert "custom/microtonal key signature(s) in measure(s) 2" in joined
    assert "review pitches in Sibelius" in joined
    assert "Studio View (staff 32767)" in joined
    assert "Stripped 2 unplaced orphan entry record(s) (46, 47)" in joined
    assert "incomplete tuplet definition(s)" in joined


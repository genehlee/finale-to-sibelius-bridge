import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from finale_file_parser.enigma.document import parse_enigma
from pydantic import ValidationError

from layout_extractor import (
    MXL_MIMETYPE,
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

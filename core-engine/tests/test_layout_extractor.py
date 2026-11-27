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
    assert hairpin.end_measure_number == 1
    assert hairpin.end_beat_position == 4.0
    assert hairpin.dx_spaces == 2.0
    assert hairpin.dy_spaces == -2.0
    assert hairpin.rh_dx_spaces == 0.0
    assert hairpin.rh_dy_spaces == 0.0

    slurs = [o for o in overrides if o.category == ObjectCategory.SLUR]
    assert len(slurs) == 1
    assert slurs[0].measure_number == 1
    assert slurs[0].beat_position == 1.0
    assert slurs[0].end_measure_number == 1
    assert slurs[0].end_beat_position == 2.0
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


def _convert_notation_fixture(tmp_path: Path, change) -> ET.Element:
    root = ET.fromstring(SAMPLE_ENIGMA_XML)
    for element in root.iter():
        element.tag = element.tag.split("}", 1)[-1]
    root.set("xmlns", "http://www.makemusic.com/2012/finale")
    change(root)
    path = write_musx_from_xml(ET.tostring(root), tmp_path / "notation.musx")
    mxl_path, _ = extract_and_convert(path, tmp_path / "out")
    with zipfile.ZipFile(mxl_path) as archive:
        return ET.fromstring(archive.read("notation.musicxml"))


def test_export_keeps_ties_on_the_correct_chord_pitch(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        for number, kind in [("1", "tieStart"), ("2", "tieEnd")]:
            entry = root.find(f"./entries/entry[@entnum='{number}']")
            entry.find("numNotes").text = "2"
            note = ET.SubElement(entry, "note", id="2")
            ET.SubElement(note, "harmLev").text = "4"
            ET.SubElement(note, "harmAlt").text = "0"
            ET.SubElement(note, kind)

    score = _convert_notation_fixture(tmp_path, change)
    notes = score.findall("./part/measure[@number='1']/note")[:4]
    assert [note.findtext("pitch/step") for note in notes] == ["C", "G", "D", "G"]
    for tag in ("tie", "notations/tied"):
        assert [[tie.get("type") for tie in note.findall(tag)] for note in notes] == [
            [], ["start"], [], ["stop"],
        ]


def test_export_keeps_positioned_rest_silent_and_positioned(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        entry = root.find("./entries/entry[@entnum='2']")
        entry.remove(entry.find("isNote"))
        entry.find("note/harmLev").text = "6"

    score = _convert_notation_fixture(tmp_path, change)
    notes = score.findall("./part/measure[@number='1']/note")
    assert len(notes) == 4
    assert notes[1].find("pitch") is None
    assert notes[1].findtext("rest/display-step") == "B"
    assert notes[1].findtext("rest/display-octave") == "4"
    assert notes[1].findtext("duration") == score.findtext("./part/measure/attributes/divisions")
    assert notes[2].findtext("pitch/step") == "E"


@pytest.mark.parametrize(
    ("interval", "adjust", "diatonic", "chromatic", "octave"),
    [(1, 2, "-1", "-2", None), (4, 1, "-4", "-7", None), (8, 2, "-1", "-2", "-1"), (-7, 0, "0", "0", "1")],
)
def test_export_keeps_written_key_and_sounding_transposition(
    tmp_path: Path, interval: int, adjust: int, diatonic: str, chromatic: str, octave: str | None,
) -> None:
    def change(root: ET.Element) -> None:
        staff = root.find("./others/staffSpec")
        keysig = ET.SubElement(ET.SubElement(staff, "transposition"), "keysig")
        ET.SubElement(keysig, "interval").text = str(interval)
        ET.SubElement(keysig, "adjust").text = str(adjust)
        key = ET.SubElement(root.find("./others/measSpec[@cmper='2']"), "keySig")
        ET.SubElement(key, "key").text = "253"

    score = _convert_notation_fixture(tmp_path, change)
    part = score.find("./part")
    assert [key.text for key in part.findall("./measure/attributes/key/fifths")] == [
        str(adjust), str(adjust - 3), str(adjust),
    ]
    transpose, = part.findall("./measure/attributes/transpose")
    assert transpose.findtext("diatonic") == diatonic
    assert transpose.findtext("chromatic") == chromatic
    assert transpose.findtext("octave-change") == octave
    if interval == 1:
        assert part.findtext("./measure/note/pitch/step") == "D"


def test_export_emits_slurs_wedges_expression_offsets_and_tuplets(tmp_path: Path) -> None:
    score = _convert_notation_fixture(tmp_path, lambda _root: None)
    m1 = score.find("./part/measure[@number='1']")
    m2 = score.find("./part/measure[@number='2']")
    assert m1 is not None and m2 is not None

    divisions = int(m1.findtext("attributes/divisions"))
    assert divisions >= 1

    dyn_dirs = [d for d in m1.findall("direction") if d.find("direction-type/dynamics") is not None]
    assert len(dyn_dirs) == 1
    assert dyn_dirs[0].findtext("offset") == str(divisions)
    assert dyn_dirs[0].findtext("voice") == "1"

    wedges = [
        (d.find("direction-type/wedge").get("type"), d.findtext("offset"))
        for d in m1.findall("direction")
        if d.find("direction-type/wedge") is not None
    ]
    assert wedges == [("crescendo", str(2 * divisions)), ("stop", str(4 * divisions))]

    m1_notes = m1.findall("note")
    assert m1_notes[1].find("notations/slur").attrib == {"type": "start", "number": "1"}
    assert m1_notes[2].find("notations/slur").attrib == {"type": "stop", "number": "1"}

    m2_notes = m2.findall("note")
    assert m2_notes[0].find("notations/tuplet").attrib == {"type": "start", "number": "1"}
    assert m2_notes[2].find("notations/tuplet").attrib == {"type": "stop", "number": "1"}


def test_export_scales_divisions_for_subbeat_hairpin_and_emits_dashed_slur_and_octave(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        dash = ET.SubElement(others, "smartShape", cmper="90")
        ET.SubElement(dash, "shapeType").text = "dashSlurUp"
        ET.SubElement(dash, "entryBased")
        s_ep = ET.SubElement(ET.SubElement(dash, "startTermSeg"), "endPt")
        ET.SubElement(s_ep, "inst").text = "1"
        ET.SubElement(s_ep, "meas").text = "1"
        ET.SubElement(s_ep, "entryNum").text = "1"
        e_ep = ET.SubElement(ET.SubElement(dash, "endTermSeg"), "endPt")
        ET.SubElement(e_ep, "inst").text = "1"
        ET.SubElement(e_ep, "meas").text = "1"
        ET.SubElement(e_ep, "entryNum").text = "4"

        octv = ET.SubElement(others, "smartShape", cmper="91")
        ET.SubElement(octv, "shapeType").text = "octaveUp"
        os_ep = ET.SubElement(ET.SubElement(octv, "startTermSeg"), "endPt")
        ET.SubElement(os_ep, "inst").text = "1"
        ET.SubElement(os_ep, "meas").text = "1"
        ET.SubElement(os_ep, "edu").text = "256"
        oe_ep = ET.SubElement(ET.SubElement(octv, "endTermSeg"), "endPt")
        ET.SubElement(oe_ep, "inst").text = "1"
        ET.SubElement(oe_ep, "meas").text = "2"
        ET.SubElement(oe_ep, "edu").text = "1024"

    score = _convert_notation_fixture(tmp_path, change)
    m1 = score.find("./part/measure[@number='1']")
    m2 = score.find("./part/measure[@number='2']")
    divisions = int(m1.findtext("attributes/divisions"))
    assert divisions % 4 == 0

    m1_notes = m1.findall("note")
    assert m1_notes[0].find("notations/slur").attrib == {
        "type": "start",
        "number": "1",
        "line-type": "dashed",
        "placement": "above",
    }
    assert m1_notes[1].find("notations/slur").attrib == {"type": "start", "number": "2"}
    assert m1_notes[2].find("notations/slur").attrib == {"type": "stop", "number": "2"}
    assert m1_notes[3].find("notations/slur").attrib == {"type": "stop", "number": "1"}

    oct_start = [d for d in m1.findall("direction") if d.find("direction-type/octave-shift") is not None]
    oct_stop = [d for d in m2.findall("direction") if d.find("direction-type/octave-shift") is not None]
    assert len(oct_start) == 1 and len(oct_stop) == 1
    assert oct_start[0].find("direction-type/octave-shift").attrib == {"type": "down", "number": "1", "size": "8"}
    assert oct_start[0].findtext("offset") == str(divisions // 4)
    assert oct_stop[0].find("direction-type/octave-shift").attrib == {"type": "stop", "number": "1", "size": "8"}
    assert oct_stop[0].findtext("offset") == str(divisions)


def test_export_preserves_part_accidental_names_trills_articulations_and_right_offsets(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        staff = root.find("./others/staffSpec")
        ET.SubElement(staff, "fullName").text = "54"
        ET.SubElement(staff, "abbrvName").text = "55"
        others = root.find("./others")
        for cmper, tid in [("54", "54"), ("55", "55")]:
            tb = ET.SubElement(others, "textBlock", cmper=cmper)
            ET.SubElement(tb, "textID").text = tid

        texts = root.find("./texts")
        bt_full = ET.SubElement(texts, "blockText", number="54")
        bt_full.text = "^fontid(9)Trumpet in B^flat()"
        bt_abbr = ET.SubElement(texts, "blockText", number="55")
        bt_abbr.text = "^fontid(9)B^flat() Tpt."

        adef_staccatissimo = ET.SubElement(others, "articDef", cmper="4")
        ET.SubElement(adef_staccatissimo, "charMain").text = "249"
        adef_fermata = ET.SubElement(others, "articDef", cmper="10")
        ET.SubElement(adef_fermata, "charMain").text = "85"

        details = root.find("./details")
        aa1 = ET.SubElement(details, "articAssign", entnum="1", inci="0")
        ET.SubElement(aa1, "articDef").text = "4"
        aa2 = ET.SubElement(details, "articAssign", entnum="8", inci="0")
        ET.SubElement(aa2, "articDef").text = "10"

        trill = ET.SubElement(others, "smartShape", cmper="95")
        ET.SubElement(trill, "shapeType").text = "trill"
        ts_ep = ET.SubElement(ET.SubElement(trill, "startTermSeg"), "endPt")
        ET.SubElement(ts_ep, "inst").text = "1"
        ET.SubElement(ts_ep, "meas").text = "1"
        ET.SubElement(ts_ep, "edu").text = "0"
        te_seg = ET.SubElement(trill, "endTermSeg")
        te_ep = ET.SubElement(te_seg, "endPt")
        ET.SubElement(te_ep, "inst").text = "1"
        ET.SubElement(te_ep, "meas").text = "1"
        ET.SubElement(te_ep, "edu").text = "2048"
        te_adj = ET.SubElement(te_seg, "endPtAdj")
        ET.SubElement(te_adj, "x").text = "12"
        ET.SubElement(te_adj, "y").text = "-24"
        ET.SubElement(te_adj, "on")

    score = _convert_notation_fixture(tmp_path, change)
    sp = score.find("./part-list/score-part")
    assert sp.findtext("part-name") == "Trumpet in B♭"
    assert sp.findtext("part-abbreviation") == "B♭ Tpt."

    m1_notes = score.findall("./part/measure[@number='1']/note")
    assert m1_notes[0].find("notations/articulations/staccatissimo") is not None
    assert m1_notes[0].find("notations/ornaments/trill-mark") is not None
    assert m1_notes[0].find("notations/ornaments/wavy-line").attrib == {"type": "start", "number": "1"}
    assert m1_notes[1].find("notations/ornaments/wavy-line").attrib == {"type": "stop", "number": "1"}

    m3_note = score.find("./part/measure[@number='3']/note")
    assert m3_note.find("notations/fermata").attrib == {"type": "upright"}

    manifest = PatchManifest.model_validate_json((tmp_path / "out" / "notation_manifest.json").read_text(encoding="utf-8"))
    trill_ov = next(o for o in manifest.object_overrides if o.category == ObjectCategory.CUSTOM_LINE)
    assert trill_ov.measure_number == 1
    assert trill_ov.end_measure_number == 1
    assert trill_ov.end_beat_position == 2.0
    assert trill_ov.dx_spaces == 0.0
    assert trill_ov.rh_dx_spaces == 1.0
    assert trill_ov.rh_dy_spaces == -2.0


def test_export_merges_braced_grand_staff_into_single_part(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")
        entries = root.find("./entries")
        texts = root.find("./texts")

        s2 = ET.SubElement(others, "staffSpec", cmper="2")
        ET.SubElement(s2, "defaultClef").text = "3"
        iu2 = ET.SubElement(others, "instUsed", cmper="0", inci="1")
        ET.SubElement(iu2, "inst").text = "2"

        clef_opts = ET.SubElement(root.find("./options"), "clefOptions")
        for idx, ch, adj in [(0, "38", "-10"), (1, "38", "-10"), (2, "38", "-10"), (3, "63", "2")]:
            cd = ET.SubElement(clef_opts, "clefDef")
            ET.SubElement(cd, "clefChar").text = ch
            ET.SubElement(cd, "adjust").text = adj

        tb = ET.SubElement(others, "textBlock", cmper="94")
        ET.SubElement(tb, "textID").text = "94"
        bt = ET.SubElement(texts, "blockText", number="94")
        bt.text = "^fontid(9)Piano"

        sg = ET.SubElement(details, "staffGroup", cmper1="0", cmper2="1")
        ET.SubElement(sg, "startInst").text = "1"
        ET.SubElement(sg, "endInst").text = "2"
        ET.SubElement(sg, "startMeas").text = "1"
        ET.SubElement(sg, "endMeas").text = "32767"
        ET.SubElement(sg, "fullID").text = "94"
        br = ET.SubElement(sg, "bracket")
        ET.SubElement(br, "id").text = "3"

        fr = ET.SubElement(others, "frameSpec", cmper="10", inci="0")
        ET.SubElement(fr, "startEntry").text = "20"
        ET.SubElement(fr, "endEntry").text = "20"
        gf = ET.SubElement(details, "gfhold", cmper1="2", cmper2="1")
        ET.SubElement(gf, "clefID").text = "3"
        ET.SubElement(gf, "frame1").text = "10"

        e20 = ET.SubElement(entries, "entry", entnum="20", prev="0", next="0")
        ET.SubElement(e20, "dura").text = "4096"
        ET.SubElement(e20, "numNotes").text = "1"
        ET.SubElement(e20, "isValid")
        ET.SubElement(e20, "isNote")
        n = ET.SubElement(e20, "note", id="1")
        ET.SubElement(n, "harmLev").text = "-7"
        ET.SubElement(n, "harmAlt").text = "0"

    score = _convert_notation_fixture(tmp_path, change)
    assert len(score.findall("./part")) == 1
    assert score.findall("./part-list/part-group") == []
    assert score.findtext("./part-list/score-part/part-name") == "Piano"
    m1 = score.find("./part/measure[@number='1']")
    assert m1.findtext("attributes/staves") == "2"
    clefs = m1.findall("attributes/clef")
    assert [(c.get("number"), c.findtext("sign")) for c in clefs] == [("1", "G"), ("2", "F")]
    assert m1.find("backup/duration") is not None
    assert {n.findtext("staff") for n in m1.findall("note")} == {"1", "2"}
    lh_note = next(n for n in m1.findall("note") if n.findtext("staff") == "2")
    assert lh_note.findtext("voice") == "5"


def test_export_preserves_explicit_accidentals_hidden_entries_and_grace_isolation(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        entries = root.find("./entries")
        e1 = root.find("./entries/entry[@entnum='1']")
        e1.attrib["prev"] = "99"
        e1.find("dura").text = "512"
        ET.SubElement(e1, "beam")
        e2 = root.find("./entries/entry[@entnum='2']")
        e2.find("dura").text = "512"
        ET.SubElement(e2.find("note"), "showAcci")
        ET.SubElement(e2.find("note"), "parenAcci")
        ET.SubElement(e3 := root.find("./entries/entry[@entnum='3']"), "ignore")

        grace = ET.Element("entry", entnum="99", prev="0", next="1")
        ET.SubElement(grace, "dura").text = "512"
        ET.SubElement(grace, "numNotes").text = "1"
        ET.SubElement(grace, "isValid")
        ET.SubElement(grace, "isNote")
        ET.SubElement(grace, "graceNote")
        ET.SubElement(grace, "slashGrace")
        gn = ET.SubElement(grace, "note", id="1")
        ET.SubElement(gn, "harmLev").text = "1"
        ET.SubElement(gn, "harmAlt").text = "1"
        entries.insert(0, grace)

        fs1 = root.find("./others/frameSpec[@cmper='1']")
        fs1.find("startEntry").text = "99"

    score = _convert_notation_fixture(tmp_path, change)
    m1_notes = score.findall("./part/measure[@number='1']/note")
    assert len(m1_notes) == 5
    assert m1_notes[0].find("grace").attrib == {"slash": "yes"}
    assert m1_notes[0].findall("beam") == []
    assert [(b.get("number"), b.text) for b in m1_notes[1].findall("beam")] == [("1", "begin")]
    assert [(b.get("number"), b.text) for b in m1_notes[2].findall("beam")] == [("1", "end")]
    acc = m1_notes[2].find("accidental")
    assert acc is not None and acc.text == "natural" and acc.get("parentheses") == "yes"
    assert m1_notes[3].get("print-object") == "no"


def test_export_parses_engraver_metronome_and_extracts_spacing_indents(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        pf = root.find("./options/pageFormatOptions/pageFormatScore")
        ET.SubElement(pf, "facingPages")
        ET.SubElement(pf, "rightPageMarginLeft").text = "216"
        ET.SubElement(pf, "rightPageMarginRight").text = "-180"
        ET.SubElement(pf, "differentFirstSysMargin")
        ET.SubElement(pf, "firstSysMarginLeft").text = "144"
        ET.SubElement(pf, "sysMarginLeft").text = "24"

        iu1 = root.find("./others/instUsed[@cmper='0']")
        ET.SubElement(iu1, "distFromTop").text = "0"
        iu2 = ET.SubElement(root.find("./others"), "instUsed", cmper="0", inci="1")
        ET.SubElement(iu2, "inst").text = "1"
        ET.SubElement(iu2, "distFromTop").text = "-288"

        t2 = root.find("./texts/expression[@number='2']")
        t2.text = "^fontTxt(Times New Roman,4096)Allegro  ^fontMus(EngraverTextT,8191){m h = c 80}"

    score = _convert_notation_fixture(tmp_path, change)
    m2 = score.find("./part/measure[@number='2']")
    tempo_dir = next(d for d in m2.findall("direction") if d.find("direction-type/metronome") is not None)
    assert tempo_dir.findtext("direction-type/words") == "Allegro"
    assert tempo_dir.findtext("direction-type/metronome/beat-unit") == "half"
    assert tempo_dir.findtext("direction-type/metronome/per-minute") == "80"
    assert tempo_dir.find("sound").get("tempo") == "160"

    manifest = PatchManifest.model_validate_json((tmp_path / "out" / "notation_manifest.json").read_text(encoding="utf-8"))
    geom = manifest.page_geometry
    assert geom.first_system_indent_mm == evpu_to_mm(144.0)
    assert geom.subsequent_system_indent_mm == evpu_to_mm(24.0)
    assert geom.spaces_between_staves == 8.0
    assert geom.right_page_left_margin_spaces is not None
    assert geom.right_page_right_margin_spaces is not None


def test_export_preserves_glissando_percussion_notehead_stems_and_empty_staff(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")
        staff1 = root.find("./others/staffSpec")
        ET.SubElement(staff1, "instUuid").text = "2575136d-9927-47bd-a727-f554c169257e"

        s2 = ET.SubElement(others, "staffSpec", cmper="2")
        ET.SubElement(s2, "instUuid").text = "69e76d62-3913-4e4a-bb6f-6c05be22abf8"
        ks = ET.SubElement(ET.SubElement(s2, "transposition"), "keysig")
        ET.SubElement(ks, "interval").text = "1"
        ET.SubElement(ks, "adjust").text = "2"

        s3 = ET.SubElement(others, "staffSpec", cmper="3")
        ET.SubElement(s3, "instUuid").text = "9579d8ec-cd47-4486-8129-3e3d938ddfd9"
        ET.SubElement(s3, "notationStyle").text = "percussion"

        iu2 = ET.SubElement(others, "instUsed", cmper="0", inci="1")
        ET.SubElement(iu2, "inst").text = "2"
        iu3 = ET.SubElement(others, "instUsed", cmper="0", inci="2")
        ET.SubElement(iu3, "inst").text = "3"

        gliss = ET.SubElement(others, "smartShape", cmper="96")
        ET.SubElement(gliss, "shapeType").text = "glissando"
        gs_ep = ET.SubElement(ET.SubElement(gliss, "startTermSeg"), "endPt")
        ET.SubElement(gs_ep, "inst").text = "1"
        ET.SubElement(gs_ep, "meas").text = "1"
        ET.SubElement(gs_ep, "entryNum").text = "1"
        ge_ep = ET.SubElement(ET.SubElement(gliss, "endTermSeg"), "endPt")
        ET.SubElement(ge_ep, "inst").text = "1"
        ET.SubElement(ge_ep, "meas").text = "1"
        ET.SubElement(ge_ep, "entryNum").text = "2"

        e1 = root.find("./entries/entry[@entnum='1']")
        ET.SubElement(e1, "upStem")
        es = ET.SubElement(details, "entrySize", entnum="2")
        ET.SubElement(es, "percent").text = "60"
        na = ET.SubElement(details, "noteAlter", entnum="3", inci="0")
        ET.SubElement(na, "noteID").text = "1"
        ET.SubElement(na, "altNhead").text = "119"

        pr = ET.SubElement(others, "playbackRoute", cmper="3")
        ET.SubElement(pr, "percMapRefID").text = "1"
        pinfo = ET.SubElement(others, "percussionNoteInfo", cmper="1", inci="0")
        ET.SubElement(pinfo, "percNoteType").text = "13"
        ET.SubElement(pinfo, "harmLev").text = "3"
        ET.SubElement(pinfo, "closedNotehead").text = "120"
        ET.SubElement(pinfo, "halfNotehead").text = "120"
        ET.SubElement(pinfo, "wholeNotehead").text = "120"
        ET.SubElement(pinfo, "dwholeNotehead").text = "120"

        fr3 = ET.SubElement(others, "frameSpec", cmper="20", inci="0")
        ET.SubElement(fr3, "startEntry").text = "30"
        ET.SubElement(fr3, "endEntry").text = "30"
        gf3 = ET.SubElement(details, "gfhold", cmper1="3", cmper2="1")
        ET.SubElement(gf3, "clefID").text = "0"
        ET.SubElement(gf3, "frame1").text = "20"
        e30 = ET.SubElement(root.find("./entries"), "entry", entnum="30", prev="0", next="0")
        ET.SubElement(e30, "dura").text = "4096"
        ET.SubElement(e30, "numNotes").text = "1"
        ET.SubElement(e30, "isValid")
        ET.SubElement(e30, "isNote")
        n30 = ET.SubElement(e30, "note", id="1")
        ET.SubElement(n30, "harmLev").text = "0"
        ET.SubElement(n30, "harmAlt").text = "0"
        pcode = ET.SubElement(details, "percussionNoteCode", entnum="30", inci="0")
        ET.SubElement(pcode, "noteID").text = "1"
        ET.SubElement(pcode, "noteCode").text = "0"

    score = _convert_notation_fixture(tmp_path, change)
    assert [sp.findtext("part-name") for sp in score.findall("./part-list/score-part")] == [
        "Flute",
        "Trumpet in B♭",
        "Tambourine",
    ]
    assert [sp.findtext("score-instrument/instrument-sound") for sp in score.findall("./part-list/score-part")] == [
        "wind.flutes.flute",
        "brass.trumpet.bflat",
        "drum.tambourine",
    ]

    p1_notes = score.findall("./part[@id='P1']/measure[@number='1']/note")
    assert p1_notes[0].findtext("stem") == "up"
    assert p1_notes[0].find("notations/slide").attrib == {"type": "start", "number": "1"}
    assert p1_notes[1].find("notations/slide").attrib == {"type": "stop", "number": "1"}
    assert p1_notes[1].find("type").get("size") == "cue"
    assert p1_notes[2].findtext("notehead") == "diamond"

    p2_m1 = score.find("./part[@id='P2']/measure[@number='1']")
    assert p2_m1.findtext("attributes/key/fifths") == "2"
    assert p2_m1.findtext("attributes/transpose/diatonic") == "-1"
    assert p2_m1.findtext("attributes/transpose/chromatic") == "-2"
    assert p2_m1.find("note/rest").get("measure") == "yes"

    p3_m1 = score.find("./part[@id='P3']/measure[@number='1']")
    assert p3_m1.findtext("attributes/clef/sign") == "percussion"
    assert p3_m1.find("note/unpitched") is not None
    assert p3_m1.findtext("note/notehead") == "x"


def test_export_preserves_arpeggiate_mordent_octave_clef_and_enharmonic_respelling(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")

        clef_opts = ET.SubElement(root.find("./options"), "clefOptions")
        for ch, adj in [(38, -10), (86, -3)]:
            cd = ET.SubElement(clef_opts, "clefDef")
            ET.SubElement(cd, "clefChar").text = str(ch)
            ET.SubElement(cd, "adjust").text = str(adj)
        root.find("./details/gfhold[@cmper2='1']/clefID").text = "1"

        adef_arp = ET.SubElement(others, "articDef", cmper="31")
        ET.SubElement(adef_arp, "charMain").text = "103"
        adef_mord = ET.SubElement(others, "articDef", cmper="16")
        ET.SubElement(adef_mord, "charMain").text = "109"
        adef_unk = ET.SubElement(others, "articDef", cmper="34")
        ET.SubElement(adef_unk, "charMain").text = "190"

        for ent, did in [("1", "31"), ("2", "16"), ("3", "34")]:
            aa = ET.SubElement(details, "articAssign", entnum=ent, inci="0")
            ET.SubElement(aa, "articDef").text = did

        e1_note = root.find("./entries/entry[@entnum='1']/note")
        e1_note.find("harmAlt").text = "1"
        ET.SubElement(e1_note, "showAcci")
        na = ET.SubElement(details, "noteAlter", entnum="1", inci="0")
        ET.SubElement(na, "noteID").text = "1"
        ET.SubElement(na, "enharmonic")

    score = _convert_notation_fixture(tmp_path, change)
    m1 = score.find("./part/measure[@number='1']")
    assert m1.findtext("attributes/clef/sign") == "G"
    assert m1.findtext("attributes/clef/clef-octave-change") == "-1"

    m1_notes = m1.findall("note")
    assert m1_notes[0].findtext("pitch/step") == "D"
    assert m1_notes[0].findtext("pitch/alter") == "-1"
    assert m1_notes[0].findtext("accidental") == "flat"
    assert m1_notes[0].find("notations/arpeggiate") is not None
    assert m1_notes[1].find("notations/ornaments/mordent") is not None

    manifest = PatchManifest.model_validate_json((tmp_path / "out" / "notation_manifest.json").read_text(encoding="utf-8"))
    assert any("unmapped glyph IDs" in w for w in manifest.warnings)


def test_export_preserves_voice2_pickup_measure_and_repeat_jumps(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        entries = root.find("./entries")

        # Measure 1 becomes a 1-quarter pickup measure (only entry 1)
        fs1 = root.find("./others/frameSpec[@cmper='1']")
        fs1.find("endEntry").text = "1"
        e1 = root.find("./entries/entry[@entnum='1']")
        e1.attrib["next"] = "0"
        for num in ("2", "3", "4"):
            el = root.find(f"./entries/entry[@entnum='{num}']")
            entries.remove(el)
        for ss in list(others.findall("smartShape")):
            others.remove(ss)

        # Measure 2: controller on entry 5 (with entry 6 in v2, and entry 7 back in v1)
        e5 = root.find("./entries/entry[@entnum='5']")
        ET.SubElement(e5, "controller")
        e5.find("dura").text = "2048"
        e5.remove(e5.find("tupletStart"))
        e6 = root.find("./entries/entry[@entnum='6']")
        ET.SubElement(e6, "v2")
        e6.find("dura").text = "2048"
        e7 = root.find("./entries/entry[@entnum='7']")
        e7.find("dura").text = "2048"
        for td in list(root.findall("./details/tupletDef")):
            root.find("./details").remove(td)

        # Repeat jumps: % segno on m1, To Coda on m2, D.S. al Coda on m3
        for cmper, txt in [("1", "%"), ("2", "To Coda"), ("3", "D.S. al Coda")]:
            tr = ET.SubElement(others, "textRepeatText", cmper=cmper)
            ET.SubElement(tr, "rptText").text = txt
        for meas, rep, act in [("1", "1", "noJump"), ("2", "2", "jumpToMark"), ("3", "3", "jumpToMark")]:
            ta = ET.SubElement(others, "textRepeatAssign", cmper=meas, inci="0")
            ET.SubElement(ta, "repnum").text = rep
            ET.SubElement(ta, "action").text = act

    score = _convert_notation_fixture(tmp_path, change)
    m1 = score.find("./part/measure[@number='1']")
    assert m1.get("implicit") == "yes"
    assert m1.find("direction/direction-type/segno") is not None
    assert m1.find("direction/sound").get("segno") == "segno"

    m2 = score.find("./part/measure[@number='2']")
    assert m2.find("backup/duration") is not None
    v1_notes = [n for n in m2.findall("note") if n.findtext("voice") == "1"]
    v2_notes = [n for n in m2.findall("note") if n.findtext("voice") == "2"]
    assert [n.findtext("pitch/step") for n in v1_notes] == ["G", "B"]
    assert [n.findtext("pitch/step") for n in v2_notes] == ["A"]
    to_coda = next(d for d in m2.findall("direction") if d.findtext("direction-type/words") == "To Coda")
    assert to_coda.find("sound").get("tocoda") == "coda"

    m3 = score.find("./part/measure[@number='3']")
    ds = next(d for d in m3.findall("direction") if d.findtext("direction-type/words") == "D.S. al Coda")
    assert ds.find("sound").get("dalsegno") == "segno"


def test_export_preserves_cross_staff_and_chord_symbols(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")
        entries = root.find("./entries")
        texts = root.find("./texts")

        s2 = ET.SubElement(others, "staffSpec", cmper="2")
        ET.SubElement(s2, "defaultClef").text = "3"
        iu2 = ET.SubElement(others, "instUsed", cmper="0", inci="1")
        ET.SubElement(iu2, "inst").text = "2"

        clef_opts = ET.SubElement(root.find("./options"), "clefOptions")
        for ch, adj in [(38, -10), (38, -10), (38, -10), (63, 2)]:
            cd = ET.SubElement(clef_opts, "clefDef")
            ET.SubElement(cd, "clefChar").text = str(ch)
            ET.SubElement(cd, "adjust").text = str(adj)

        tb = ET.SubElement(others, "textBlock", cmper="94")
        ET.SubElement(tb, "textID").text = "94"
        bt = ET.SubElement(texts, "blockText", number="94")
        bt.text = "^fontid(9)Piano"

        sg = ET.SubElement(details, "staffGroup", cmper1="0", cmper2="1")
        ET.SubElement(sg, "startInst").text = "1"
        ET.SubElement(sg, "endInst").text = "2"
        ET.SubElement(sg, "startMeas").text = "1"
        ET.SubElement(sg, "endMeas").text = "32767"
        ET.SubElement(sg, "fullID").text = "94"
        ET.SubElement(ET.SubElement(sg, "bracket"), "id").text = "3"

        fr = ET.SubElement(others, "frameSpec", cmper="10", inci="0")
        ET.SubElement(fr, "startEntry").text = "20"
        ET.SubElement(fr, "endEntry").text = "20"
        gf = ET.SubElement(details, "gfhold", cmper1="2", cmper2="1")
        ET.SubElement(gf, "clefID").text = "3"
        ET.SubElement(gf, "frame1").text = "10"

        e20 = ET.SubElement(entries, "entry", entnum="20", prev="0", next="0")
        ET.SubElement(e20, "dura").text = "4096"
        ET.SubElement(e20, "numNotes").text = "1"
        ET.SubElement(e20, "isValid")
        ET.SubElement(e20, "isNote")
        n = ET.SubElement(e20, "note", id="1")
        ET.SubElement(n, "harmLev").text = "-7"
        ET.SubElement(n, "harmAlt").text = "0"

        # Cross-staff note 2 (entnum=2 on staff 1) moved to staff 2
        e2 = root.find("./entries/entry[@entnum='2']")
        ET.SubElement(e2, "crossStaff")
        ET.SubElement(e2.find("note"), "crossStaff")
        cs = ET.SubElement(details, "crossStaff", entnum="2", inci="0")
        ET.SubElement(cs, "noteID").text = "1"
        ET.SubElement(cs, "instrument").text = "2"

        # Chord symbol Dm7/G at beat 2 (horzEdu=1024) on staff 1, measure 1
        for idx, ch_code in enumerate([109, 55]):  # "m7"
            csuf = ET.SubElement(others, "chordSuffix", cmper="12", inci=str(idx))
            ET.SubElement(csuf, "suffix").text = str(ch_code)
        cplay = ET.SubElement(others, "chordSuffixPlay", cmper="12", inci="0")
        for idx, semi in enumerate([3, 7, 10]):
            ET.SubElement(cplay, f"semi{idx}").text = str(semi)
        ca = ET.SubElement(details, "chordAssign", cmper1="1", cmper2="1", inci="0")
        ET.SubElement(ca, "suffix").text = "12"
        ET.SubElement(ca, "rootScaleNum").text = "1"
        ET.SubElement(ca, "rootAlter").text = "0"
        ET.SubElement(ca, "showRoot")
        ET.SubElement(ca, "showSuffix")
        ET.SubElement(ca, "bassScaleNum").text = "4"
        ET.SubElement(ca, "bassAlter").text = "0"
        ET.SubElement(ca, "showAltBass")
        ET.SubElement(ca, "horzEdu").text = "1024"

    score = _convert_notation_fixture(tmp_path, change)
    m1 = score.find("./part/measure[@number='1']")
    rh_notes = [n for n in m1.findall("note") if n.findtext("voice") == "1"]
    assert [n.findtext("staff") for n in rh_notes] == ["1", "2", "1", "1"]

    harmony = m1.find("harmony")
    assert harmony is not None
    assert harmony.findtext("root/root-step") == "D"
    assert harmony.findtext("kind") == "minor-seventh"
    assert harmony.find("kind").get("text") == "m7"
    assert harmony.findtext("bass/bass-step") == "G"
    assert harmony.findtext("offset") == m1.findtext("attributes/divisions")
    assert harmony.findtext("staff") == "1"


def _assert_musicxml_ordering(score: ET.Element) -> None:
    note_order = [
        "grace", "cue", "chord", "pitch", "rest", "duration", "tie",
        "instrument", "footnote", "level", "voice", "type", "dot",
        "accidental", "time-modification", "stem", "notehead", "notehead-text",
        "staff", "beam", "notations", "lyric",
    ]
    notations_order = [
        "tied", "slur", "tuplet", "glissando", "slide", "ornaments",
        "technical", "articulations", "dynamics", "fermata", "arpeggiate",
    ]
    attrs_order = ["divisions", "key", "time", "staves", "part-symbol", "instruments", "clef", "staff-details", "transpose"]
    for note in score.findall(".//note"):
        ranks = [note_order.index(c.tag) for c in note if c.tag in note_order]
        assert ranks == sorted(ranks), f"Out-of-order <note> children: {[c.tag for c in note]}"
        for notations in note.findall("notations"):
            nranks = [notations_order.index(c.tag) for c in notations if c.tag in notations_order]
            assert nranks == sorted(nranks), f"Out-of-order <notations> children: {[c.tag for c in notations]}"
    for attrs in score.findall(".//attributes"):
        aranks = [attrs_order.index(c.tag) for c in attrs if c.tag in attrs_order]
        assert aranks == sorted(aranks), f"Out-of-order <attributes> children: {[c.tag for c in attrs]}"


def test_export_preserves_secbeam_forward_hooks_and_mid_measure_clefs(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")
        entries = root.find("./entries")

        # Measure 1: [8th, 16th, dotted-8th] (mid-group forward hook) then 4 sixteenths with secBeam on 3rd
        # Keep total = 4096 EDU (512 + 256 + 768 + 4*256 + 1536 = 4096)
        for num in ("1", "2", "3", "4"):
            entries.remove(root.find(f"./entries/entry[@entnum='{num}']"))
        seq = [
            ("1", 512, True, False),
            ("2", 256, False, False),
            ("3", 768, False, False),
            ("4", 256, True, False),
            ("40", 256, False, False),
            ("41", 256, False, True),
            ("42", 256, False, False),
            ("43", 1536, False, False),
        ]
        for idx, (ent, dura, starts, sec) in enumerate(seq):
            prev_e = seq[idx - 1][0] if idx > 0 else "0"
            next_e = seq[idx + 1][0] if idx + 1 < len(seq) else "0"
            e = ET.SubElement(entries, "entry", entnum=ent, prev=prev_e, next=next_e)
            ET.SubElement(e, "dura").text = str(dura)
            ET.SubElement(e, "numNotes").text = "1"
            ET.SubElement(e, "isValid")
            ET.SubElement(e, "isNote")
            if starts:
                ET.SubElement(e, "beam")
            if sec:
                ET.SubElement(e, "secBeam")
            n = ET.SubElement(e, "note", id="1")
            ET.SubElement(n, "harmLev").text = str(idx % 5)
            ET.SubElement(n, "harmAlt").text = "0"
        root.find("./others/frameSpec[@cmper='1']/endEntry").text = "43"

        # Mid-measure clef change on m1 at xEduPos=2048 -> bass clef (index 1)
        clef_opts = ET.SubElement(root.find("./options"), "clefOptions")
        for ch, adj in [(38, -10), (63, 2)]:
            cd = ET.SubElement(clef_opts, "clefDef")
            ET.SubElement(cd, "clefChar").text = str(ch)
            ET.SubElement(cd, "adjust").text = str(adj)
        cl = ET.SubElement(others, "clefList", cmper="5", inci="0")
        ET.SubElement(cl, "clef").text = "1"
        ET.SubElement(cl, "xEduPos").text = "2048"
        gf1 = details.find("./gfhold[@cmper1='1'][@cmper2='1']")
        ET.SubElement(gf1, "clefListID").text = "5"

    score = _convert_notation_fixture(tmp_path, change)
    _assert_musicxml_ordering(score)
    m1 = score.find("./part/measure[@number='1']")
    m1_notes = m1.findall("note")
    # 2nd note (16th in [8th, 16th, dotted-8th]) gets forward hook
    b2_lvl2 = next(b.text for b in m1_notes[1].findall("beam") if b.get("number") == "2")
    assert b2_lvl2 == "forward hook"
    # 4 sixteenths (indices 3,4,5,6) split level-2 beam at index 5 (secBeam)
    assert [next(b.text for b in m1_notes[i].findall("beam") if b.get("number") == "2") for i in (3, 4, 5, 6)] == [
        "begin", "end", "begin", "end"
    ]
    mid_clefs = [c for c in m1.findall("attributes/clef") if c.findtext("sign") == "F"]
    assert len(mid_clefs) == 1
    assert mid_clefs[0].findtext("line") == "4"


def test_export_preserves_composite_display_abbreviated_timesigs_and_barlines(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        # timeUpper 10 -> 2+3; timeLower 10 -> 512 (8th)
        tu = ET.SubElement(others, "timeUpper", cmper="10")
        for val, start in [(2, True), (3, False)]:
            d = ET.SubElement(tu, "tudata")
            ET.SubElement(d, "integer").text = str(val)
            if start:
                ET.SubElement(d, "startGroup")
        tl = ET.SubElement(others, "timeLower", cmper="10")
        tld = ET.SubElement(tl, "tldata")
        ET.SubElement(tld, "integer").text = "512"
        ET.SubElement(tld, "startGroup")

        ms1 = others.find("./measSpec[@cmper='1']")
        ms1.find("beats").text = "10"
        ms1.find("divbeat").text = "10"
        ET.SubElement(ms1, "altNumTsig")
        ET.SubElement(ms1, "altDenTsig")

        ms2 = others.find("./measSpec[@cmper='2']")
        ET.SubElement(ms2, "useDisplayTimesig")
        ET.SubElement(ms2, "dispBeats").text = "2"
        ET.SubElement(ms2, "dispDivbeat").text = "2048"
        ET.SubElement(ms2, "abbrvTime")

        ms3 = others.find("./measSpec[@cmper='3']")
        ET.SubElement(ms3, "abbrvTime")
        ET.SubElement(ms3, "barline").text = "dash"

    score = _convert_notation_fixture(tmp_path, change)
    _assert_musicxml_ordering(score)
    m1 = score.find("./part/measure[@number='1']")
    assert m1.findtext("attributes/time/beats") == "2+3"
    assert m1.findtext("attributes/time/beat-type") == "8"

    m2 = score.find("./part/measure[@number='2']")
    assert m2.find("attributes/time").get("symbol") == "cut"
    assert m2.findtext("attributes/time/beats") == "2"
    assert m2.findtext("attributes/time/beat-type") == "2"

    m3 = score.find("./part/measure[@number='3']")
    assert m3.find("attributes/time").get("symbol") == "common"
    assert m3.findtext("barline[@location='right']/bar-style") == "dashed"


def test_export_preserves_chromatic_transposition_key_wrap_chorus_lyrics_and_repeat_ending(tmp_path: Path) -> None:
    def change(root: ET.Element) -> None:
        others = root.find("./others")
        details = root.find("./details")
        entries = root.find("./entries")
        texts = root.find("./texts")

        # Staff 1: chromatic transposition up minor 3rd (diatonic=2, alteration=-1)
        s1 = others.find("./staffSpec[@cmper='1']")
        tr1 = ET.SubElement(s1, "transposition")
        ch1 = ET.SubElement(tr1, "chromatic")
        ET.SubElement(ch1, "diatonic").text = "2"
        ET.SubElement(ch1, "alteration").text = "-1"

        # Staff 2: Bb Trumpet (interval=1, adjust=2) in Concert F# major (fifths=6 -> raw +8, wrapped to -4 Db major)
        ms1 = others.find("./measSpec[@cmper='1']")
        ks = ET.SubElement(ms1, "keySig")
        ET.SubElement(ks, "key").text = "6"
        s2 = ET.SubElement(others, "staffSpec", cmper="2")
        ks2 = ET.SubElement(ET.SubElement(s2, "transposition"), "keysig")
        ET.SubElement(ks2, "interval").text = "1"
        ET.SubElement(ks2, "adjust").text = "2"
        iu2 = ET.SubElement(others, "instUsed", cmper="0", inci="1")
        ET.SubElement(iu2, "inst").text = "2"
        fr = ET.SubElement(others, "frameSpec", cmper="10", inci="0")
        ET.SubElement(fr, "startEntry").text = "20"
        ET.SubElement(fr, "endEntry").text = "20"
        gf2 = ET.SubElement(details, "gfhold", cmper1="2", cmper2="1")
        ET.SubElement(gf2, "clefID").text = "0"
        ET.SubElement(gf2, "frame1").text = "10"
        e20 = ET.SubElement(entries, "entry", entnum="20", prev="0", next="0")
        ET.SubElement(e20, "dura").text = "4096"
        ET.SubElement(e20, "numNotes").text = "1"
        ET.SubElement(e20, "isValid")
        ET.SubElement(e20, "isNote")
        n20 = ET.SubElement(e20, "note", id="1")
        ET.SubElement(n20, "harmLev").text = "0"
        ET.SubElement(n20, "harmAlt").text = "0"

        # Verse 1 + Chorus 1 on entry 1
        ET.SubElement(texts, "verse", number="1").text = "La"
        ET.SubElement(texts, "chorus", number="1").text = "Oh"
        lv = ET.SubElement(details, "lyrDataVerse", entnum="1", inci="0")
        ET.SubElement(lv, "lyricNumber").text = "1"
        ET.SubElement(lv, "syll").text = "1"
        lc = ET.SubElement(details, "lyrDataChorus", entnum="1", inci="0")
        ET.SubElement(lc, "lyricNumber").text = "1"
        ET.SubElement(lc, "syll").text = "1"

        # Repeat ending with custom text "1.-3." on measure 3
        ET.SubElement(others, "repeatEndingStart", cmper="3")
        pl = ET.SubElement(others, "repeatPassList", cmper="3")
        ET.SubElement(pl, "act").text = "1"
        ET.SubElement(others.find("./measSpec[@cmper='3']"), "barEnding")
        ret = ET.SubElement(others, "repeatEndingText", cmper="3")
        ET.SubElement(ret, "rptText").text = "1.-3."

    score = _convert_notation_fixture(tmp_path, change)
    _assert_musicxml_ordering(score)

    p1_m1 = score.find("./part[@id='P1']/measure[@number='1']")
    assert p1_m1.findtext("attributes/key/fifths") == "6"
    assert p1_m1.findtext("attributes/transpose/diatonic") == "-2"
    assert p1_m1.findtext("attributes/transpose/chromatic") == "-3"
    # Note 1 was F#4 (concert tonic in F# major) -> minor 3rd up = A4
    p1_n1 = p1_m1.find("note")
    assert p1_n1.findtext("pitch/step") == "A"
    assert p1_n1.findtext("pitch/alter") is None
    assert [(l.get("number"), l.findtext("text")) for l in p1_n1.findall("lyric")] == [("1", "La"), ("2", "Oh")]

    p2_m1 = score.find("./part[@id='P2']/measure[@number='1']")
    assert p2_m1.findtext("attributes/key/fifths") == "-4"
    assert p2_m1.findtext("attributes/transpose/diatonic") == "-1"
    assert p2_m1.findtext("attributes/transpose/chromatic") == "-2"

    p1_m3 = score.find("./part[@id='P1']/measure[@number='3']")
    assert p1_m3.findtext("barline[@location='left']/ending") == "1.-3."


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


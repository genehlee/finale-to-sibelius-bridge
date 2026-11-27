from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from finale_file_parser.enigma.document import EnigmaDocument, Record, field_int
from finale_file_parser.enigma.expressions import SCORE_WIDE_STAFF, expressions_by_measure
from finale_file_parser.enigma.groups import staff_groups, staff_order
from finale_file_parser.enigma.jumps import jumps_by_measure
from finale_file_parser.enigma.clef import ClefSign, clef_definitions, clefs_by_measure, default_clefs
from finale_file_parser.enigma.location import EntryLocation
from finale_file_parser.enigma.percussion import percussion_notes
from finale_file_parser.enigma.pitch import read_transposition
from finale_file_parser.enigma.text import plain_text, text_block
from finale_file_parser.enigma.to_ir import RESERVED_STAFF
from finale_file_parser.enigma.tuplet import entry_chain, tuplets_by_entry
from finale_file_parser.export.musicxml import prints_as_words
from lxml import etree

from instrument_data import instrument_info
from notation_extras import (
    KeyWrapOverride,
    apply_chord_symbols,
    apply_chorus_section_lyrics,
    apply_chromatic_transpositions,
    apply_cross_staff,
    apply_key_wrap_overrides,
    apply_mid_measure_clefs,
    apply_pickup_measures,
    apply_repeat_ending_texts,
    apply_repeat_jumps_and_symbols,
    apply_time_signatures_and_barlines,
)

_EDU_PER_QUARTER = 1024
_MAX_SCALED_DIVISIONS = 100_000

_METRONOME_FONT_RE = re.compile(
    r"\^fontMus\((?:EngraverTextT|MaestroTimes)[^)]*\)(?:\^[A-Za-z]+\([^)]*\))*"
    r"\s*\{?\s*(?:m\s+)?(?P<unit>[whqesx])(?P<dot>\.)?\s*=\s*(?:c\s+)?(?P<bpm>\d+)\s*\}?\s*$",
    re.IGNORECASE,
)
_METRONOME_UNIT_MAP = {
    "w": ("whole", 4.0),
    "h": ("half", 2.0),
    "q": ("quarter", 1.0),
    "e": ("eighth", 0.5),
    "s": ("16th", 0.25),
    "x": ("16th", 0.25),
}
_ENIGMA_ACCIDENTAL_INSERTS = (
    (re.compile(r"\^doubleflat\(\)", re.IGNORECASE), "𝄫"),
    (re.compile(r"\^doublesharp\(\)", re.IGNORECASE), "𝄪"),
    (re.compile(r"\^flat\(\)", re.IGNORECASE), "♭"),
    (re.compile(r"\^sharp\(\)", re.IGNORECASE), "♯"),
    (re.compile(r"\^natural\(\)", re.IGNORECASE), "♮"),
)

_SLUR_TYPES = frozenset(
    {
        "",
        "slurDown",
        "slurUp",
        "slurAuto",
        "dashSlurDown",
        "dashSlurUp",
        "dashSlurAuto",
        "dashContourSlurDown",
        "dashContourSlurUp",
        "dashContourSlurAuto",
    }
)
_DASHED_SLUR_TYPES = frozenset(
    {
        "dashSlurDown",
        "dashSlurUp",
        "dashSlurAuto",
        "dashContourSlurDown",
        "dashContourSlurUp",
        "dashContourSlurAuto",
    }
)
_HAIRPIN_MAP = {
    "cresc": "crescendo",
    "decresc": "diminuendo",
}
_OCTAVE_SHIFT_MAP = {
    "octaveUp": ("down", "above"),
    "octaveDown": ("up", "below"),
}

_STACCATISSIMO_CHARS = frozenset({249, 223})
_FERMATA_CHARS = frozenset({85, 117})
_ARPEGGIO_CHARS = frozenset({103})
_MORDENT_CHARS = frozenset({109})

_OCTAVE_CLEF_CHARS = {
    86: ("G", 2, -1),
    160: ("G", 2, 1),
    230: ("F", 4, -1),
}

_NOTATION_ORDER = {
    "tied": 0,
    "slur": 1,
    "tuplet": 2,
    "glissando": 3,
    "slide": 4,
    "ornaments": 5,
    "technical": 6,
    "articulations": 7,
    "dynamics": 8,
    "fermata": 9,
    "arpeggiate": 10,
}

_NOTE_BEFORE_STAFF = frozenset(
    {"grace", "chord", "pitch", "rest", "duration", "tie", "instrument", "voice", "type", "dot", "accidental", "time-modification", "stem", "notehead"}
)
_ATTR_BEFORE_STAVES = frozenset({"divisions", "key", "time"})


@dataclass(frozen=True)
class _SpanEndpoint:
    part_id: str
    measure_num: int
    edu: int


@dataclass(frozen=True)
class _DirectionSpan:
    kind: str
    start_type: str
    placement: str
    start: _SpanEndpoint
    end: _SpanEndpoint
    size: Optional[str] = None


def _is_score_record(record: Record) -> bool:
    return "part" not in record.attrs


def _nested(record: Record, name: str) -> Optional[Record]:
    val = record.fields.get(name)
    return val if isinstance(val, Record) else None


def _lowest_free(active_numbers: set[int]) -> int:
    num = 1
    while num in active_numbers:
        num += 1
    return num


def _resolve_enigma_text(markup: str) -> str:
    text = markup
    for pattern, glyph in _ENIGMA_ACCIDENTAL_INSERTS:
        text = pattern.sub(glyph, text)
    return plain_text(text)


def _resolved_text_block(doc: EnigmaDocument, ref: object) -> str:
    if not isinstance(ref, str):
        return ""
    num = field_int(ref)
    if num is None:
        return ""
    raw = text_block(doc, num)
    return _resolve_enigma_text(raw) if raw else ""


def _insert_notation(note_el: etree._Element, tag: str, attrib: Dict[str, str]) -> etree._Element:
    notations = note_el.find("notations")
    if notations is None:
        notations = etree.Element("notations")
        insert_idx = len(note_el)
        for idx, child in enumerate(note_el):
            if child.tag == "lyric":
                insert_idx = idx
                break
        note_el.insert(insert_idx, notations)

    target_rank = _NOTATION_ORDER.get(tag, 99)
    child_idx = len(notations)
    for idx, child in enumerate(notations):
        if _NOTATION_ORDER.get(child.tag, 99) > target_rank:
            child_idx = idx
            break
    el = etree.Element(tag, attrib)
    notations.insert(child_idx, el)
    return el


def _insert_direction_before_notes(measure_el: etree._Element, direction_el: etree._Element) -> None:
    insert_idx = len(measure_el)
    for idx, child in enumerate(measure_el):
        if child.tag in {"note", "backup", "forward"} or (
            child.tag == "barline" and child.get("location") == "right"
        ):
            insert_idx = idx
            break
    measure_el.insert(insert_idx, direction_el)


def _scale_part_divisions(part_el: etree._Element, edus: List[int], min_divisions: int = 1) -> int:
    first_meas = part_el.find("measure")
    if first_meas is None:
        return 1
    div_el = first_meas.find("attributes/divisions")
    if div_el is None or not div_el.text:
        return 1
    current = int(div_el.text)
    if current <= 0:
        return 1

    target = math.lcm(current, min_divisions) if min_divisions > 0 else current
    for edu in edus:
        if edu <= 0:
            continue
        denom = Fraction(edu, _EDU_PER_QUARTER).denominator
        candidate = math.lcm(target, denom)
        if candidate <= _MAX_SCALED_DIVISIONS:
            target = candidate

    if target > current:
        factor = target // current
        div_el.text = str(target)
        for dur_el in part_el.findall(".//duration"):
            if dur_el.text:
                dur_el.text = str(int(dur_el.text) * factor)
        for off_el in part_el.findall(".//direction/offset"):
            if off_el.text:
                off_el.text = str(int(off_el.text) * factor)
    return target


def _edu_to_divisions(edu: int, divisions: int) -> int:
    if edu <= 0:
        return 0
    return int(round(edu * divisions / _EDU_PER_QUARTER))


def _build_entry_beat_lookup(
    entry_beats: Dict[Tuple[int, int, int, int], float],
) -> Dict[Tuple[int, int, int], float]:
    out: Dict[Tuple[int, int, int], float] = {}
    for (entnum, staff, measure, layer), beat in sorted(
        entry_beats.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3])
    ):
        key = (entnum, staff, measure)
        if key not in out:
            out[key] = beat
    return out


def _collect_expression_timings(
    doc: EnigmaDocument,
    part_ids: List[str],
) -> Dict[Tuple[str, int], List[Tuple[int, Optional[int]]]]:
    if not part_ids:
        return {}
    by_measure = expressions_by_measure(doc)
    raw_by_key: Dict[Tuple[int, int], List[Tuple[int, Optional[int]]]] = defaultdict(list)

    definitions = {
        cmper: rec
        for rec in doc.others.of_tag("textExprDef")
        if _is_score_record(rec)
        for cmper in [field_int(rec.attrs.get("cmper"))]
        if cmper is not None
    }
    on_a_staff: set[Tuple[int, int]] = set()
    for rec in doc.others.of_tag("measExprAssign"):
        if not _is_score_record(rec):
            continue
        m = field_int(rec.attrs.get("cmper"))
        s = field_int(rec.fields.get("staffAssign"))
        e = field_int(rec.fields.get("textExprID"))
        if m is not None and s is not None and e is not None and s != SCORE_WIDE_STAFF:
            on_a_staff.add((m, e))

    expr_cursors: Dict[Tuple[int, int], int] = defaultdict(int)
    for rec in doc.others.of_tag("measExprAssign"):
        if not _is_score_record(rec):
            continue
        measure = field_int(rec.attrs.get("cmper"))
        staff = field_int(rec.fields.get("staffAssign"))
        expr_id = field_int(rec.fields.get("textExprID"))
        if measure is None or staff is None or expr_id is None:
            continue
        if expr_id not in definitions:
            continue
        if staff == SCORE_WIDE_STAFF and (measure, expr_id) in on_a_staff:
            continue

        items = by_measure.get((staff, measure), ())
        cursor = expr_cursors[(staff, measure)]
        if cursor >= len(items):
            continue
        expr = items[cursor]
        expr_cursors[(staff, measure)] = cursor + 1

        if expr.is_rehearsal or expr.marking or prints_as_words(expr):
            horz_edu = field_int(rec.fields.get("horzEduOff")) or 0
            layer = field_int(rec.fields.get("layer"))
            raw_by_key[(staff, measure)].append((max(0, horz_edu), layer))

    top_part = part_ids[0]
    out: Dict[Tuple[str, int], List[Tuple[int, Optional[int]]]] = defaultdict(list)
    for (staff, measure), entries in raw_by_key.items():
        if staff != SCORE_WIDE_STAFF:
            out[(f"P{staff}", measure)].extend(entries)
    for (staff, measure), entries in raw_by_key.items():
        if staff == SCORE_WIDE_STAFF:
            out[(top_part, measure)].extend(entries)
    return out


def _parse_span_endpoint(
    end_pt: Record,
    beat_lookup: Dict[Tuple[int, int, int], float],
) -> Optional[_SpanEndpoint]:
    inst = field_int(end_pt.fields.get("inst"))
    meas = field_int(end_pt.fields.get("meas"))
    if inst is None or meas is None or inst <= 0 or meas <= 0:
        return None
    raw_edu = field_int(end_pt.fields.get("edu"))
    if raw_edu is not None:
        edu = max(0, raw_edu)
    else:
        entnum = field_int(end_pt.fields.get("entryNum"))
        if entnum is not None and (entnum, inst, meas) in beat_lookup:
            edu = max(0, int(round(beat_lookup[(entnum, inst, meas)] * _EDU_PER_QUARTER)))
        else:
            edu = 0
    return _SpanEndpoint(part_id=f"P{inst}", measure_num=meas, edu=edu)


def _collect_direction_spans(
    doc: EnigmaDocument,
    beat_lookup: Dict[Tuple[int, int, int], float],
) -> List[_DirectionSpan]:
    spans: List[_DirectionSpan] = []
    for rec in doc.others.of_tag("smartShape"):
        if not _is_score_record(rec):
            continue
        shape_type = rec.fields.get("shapeType")
        if not isinstance(shape_type, str):
            continue

        if shape_type in _HAIRPIN_MAP:
            kind = "wedge"
            start_type = _HAIRPIN_MAP[shape_type]
            placement = "below"
            size = None
        elif shape_type in _OCTAVE_SHIFT_MAP:
            kind = "octave-shift"
            start_type, placement = _OCTAVE_SHIFT_MAP[shape_type]
            size = "8"
        else:
            continue

        start_seg = _nested(rec, "startTermSeg")
        end_seg = _nested(rec, "endTermSeg")
        start_pt = _nested(start_seg, "endPt") if start_seg is not None else None
        end_pt = _nested(end_seg, "endPt") if end_seg is not None else None
        if start_pt is None or end_pt is None:
            continue

        s_ep = _parse_span_endpoint(start_pt, beat_lookup)
        e_ep = _parse_span_endpoint(end_pt, beat_lookup)
        if s_ep is None or e_ep is None or s_ep.part_id != e_ep.part_id:
            continue
        if (e_ep.measure_num, e_ep.edu) < (s_ep.measure_num, s_ep.edu):
            continue
        spans.append(
            _DirectionSpan(
                kind=kind,
                start_type=start_type,
                placement=placement,
                start=s_ep,
                end=e_ep,
                size=size,
            )
        )
    return spans


def _apply_slurs(
    doc: EnigmaDocument,
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    slurs_by_part: Dict[str, List[Tuple[int, int, str, etree._Element, etree._Element]]] = defaultdict(list)

    for rec in doc.others.of_tag("smartShape"):
        if not _is_score_record(rec):
            continue
        raw_type = rec.fields.get("shapeType")
        shape_type = raw_type if isinstance(raw_type, str) else ""
        if shape_type not in _SLUR_TYPES:
            continue

        start_seg = _nested(rec, "startTermSeg")
        end_seg = _nested(rec, "endTermSeg")
        start_pt = _nested(start_seg, "endPt") if start_seg is not None else None
        end_pt = _nested(end_seg, "endPt") if end_seg is not None else None
        if start_pt is None or end_pt is None:
            continue

        s_inst = field_int(start_pt.fields.get("inst"))
        e_inst = field_int(end_pt.fields.get("inst"))
        s_ent = field_int(start_pt.fields.get("entryNum"))
        e_ent = field_int(end_pt.fields.get("entryNum"))
        if s_inst is None or s_ent is None or e_ent is None or s_ent == e_ent:
            continue
        if e_inst is not None and e_inst != s_inst:
            continue

        part_id = f"P{s_inst}"
        s_target = note_by_part_entry.get((part_id, s_ent))
        e_target = note_by_part_entry.get((part_id, e_ent))
        if s_target is None or e_target is None:
            continue
        s_ord, s_note = s_target
        e_ord, e_note = e_target
        if e_ord <= s_ord:
            continue
        slurs_by_part[part_id].append((s_ord, e_ord, shape_type, s_note, e_note))

    for part_slurs in slurs_by_part.values():
        part_slurs.sort(key=lambda item: (item[0], item[1]))
        active: List[Tuple[int, int]] = []
        for s_ord, e_ord, shape_type, s_note, e_note in part_slurs:
            active = [(end_o, num) for end_o, num in active if end_o > s_ord]
            num = _lowest_free({n for _, n in active})
            active.append((e_ord, num))

            start_attrs: Dict[str, str] = {"type": "start", "number": str(num)}
            if shape_type in _DASHED_SLUR_TYPES:
                start_attrs["line-type"] = "dashed"
            if shape_type.endswith("Up"):
                start_attrs["placement"] = "above"
            elif shape_type.endswith("Down"):
                start_attrs["placement"] = "below"

            _insert_notation(s_note, "slur", start_attrs)
            _insert_notation(e_note, "slur", {"type": "stop", "number": str(num)})


def _apply_trills(
    doc: EnigmaDocument,
    beat_lookup: Dict[Tuple[int, int, int], float],
    locations: Dict[int, Tuple[EntryLocation, ...]],
    measure_map: Dict[Tuple[str, int], etree._Element],
    divisions_by_part: Dict[str, int],
) -> None:
    measure_notes: Dict[Tuple[str, int], List[Tuple[int, int, etree._Element]]] = defaultdict(list)
    for (part_id, meas_num), meas_el in measure_map.items():
        cursor = 0
        first_voice: Optional[str] = None
        for note_el in meas_el.findall("note"):
            if note_el.find("chord") is not None:
                continue
            voice = note_el.findtext("voice") or "1"
            if first_voice is None:
                first_voice = voice
            if voice != first_voice:
                continue
            dur = field_int(note_el.findtext("duration")) or 0
            measure_notes[(part_id, meas_num)].append((cursor, cursor + dur, note_el))
            cursor += dur

    active_by_part: Dict[str, List[Tuple[Tuple[int, int], int]]] = defaultdict(list)
    for rec in doc.others.of_tag("smartShape"):
        if not _is_score_record(rec) or rec.fields.get("shapeType") != "trill":
            continue
        start_seg = _nested(rec, "startTermSeg")
        end_seg = _nested(rec, "endTermSeg")
        start_pt = _nested(start_seg, "endPt") if start_seg is not None else None
        end_pt = _nested(end_seg, "endPt") if end_seg is not None else None
        if start_pt is None or end_pt is None:
            continue
        s_ep = _parse_span_endpoint(start_pt, beat_lookup)
        e_ep = _parse_span_endpoint(end_pt, beat_lookup)
        if s_ep is None or e_ep is None or s_ep.part_id != e_ep.part_id:
            continue

        part_id = s_ep.part_id
        divs = divisions_by_part.get(part_id, 1)
        start_div = _edu_to_divisions(s_ep.edu, divs)
        end_div = _edu_to_divisions(e_ep.edu, divs)

        start_candidates = measure_notes.get((part_id, s_ep.measure_num), [])
        end_candidates = measure_notes.get((part_id, e_ep.measure_num), [])
        if not start_candidates or not end_candidates:
            continue

        s_note = min(start_candidates, key=lambda item: abs(item[0] - start_div))[2]
        e_matches = [item for item in end_candidates if item[0] < end_div]
        e_note = (
            max(e_matches, key=lambda item: item[0])[2]
            if e_matches
            else min(end_candidates, key=lambda item: abs(item[0] - end_div))[2]
        )

        active = active_by_part[part_id]
        start_pos = (s_ep.measure_num, s_ep.edu)
        end_pos = (e_ep.measure_num, e_ep.edu)
        active[:] = [(ep, n) for ep, n in active if ep > start_pos]
        num = _lowest_free({n for _, n in active})
        active.append((end_pos, num))

        s_orn = _insert_ornament_container(s_note)
        etree.SubElement(s_orn, "trill-mark")
        etree.SubElement(s_orn, "wavy-line", {"type": "start", "number": str(num)})
        e_orn = _insert_ornament_container(e_note)
        etree.SubElement(e_orn, "wavy-line", {"type": "stop", "number": str(num)})


def _insert_ornament_container(note_el: etree._Element) -> etree._Element:
    notations = note_el.find("notations")
    if notations is not None:
        existing = notations.find("ornaments")
        if existing is not None:
            return existing
    return _insert_notation(note_el, "ornaments", {})


def _apply_extra_articulations(
    doc: EnigmaDocument,
    locations: Dict[int, Tuple[EntryLocation, ...]],
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    char_by_def: Dict[int, int] = {}
    for rec in doc.others.of_tag("articDef"):
        if not _is_score_record(rec):
            continue
        cmper = field_int(rec.attrs.get("cmper"))
        ch = field_int(rec.fields.get("charMain"))
        if cmper is not None and ch is not None:
            char_by_def[cmper] = ch

    for rec in doc.details.of_tag("articAssign"):
        entnum = field_int(rec.attrs.get("entnum"))
        def_id = field_int(rec.fields.get("articDef"))
        if entnum is None or def_id is None:
            continue
        ch = char_by_def.get(def_id)
        if ch not in _STACCATISSIMO_CHARS and ch not in _FERMATA_CHARS and ch not in _ARPEGGIO_CHARS and ch not in _MORDENT_CHARS:
            continue
        for loc in locations.get(entnum, ()):
            target = note_by_part_entry.get((f"P{loc.staff}", entnum))
            if target is None:
                continue
            _, note_el = target
            if ch in _STACCATISSIMO_CHARS:
                notations = note_el.find("notations")
                artics = notations.find("articulations") if notations is not None else None
                if artics is None:
                    artics = _insert_notation(note_el, "articulations", {})
                if artics.find("staccatissimo") is None:
                    etree.SubElement(artics, "staccatissimo")
            elif ch in _FERMATA_CHARS:
                notations = note_el.find("notations")
                if notations is None or notations.find("fermata") is None:
                    _insert_notation(note_el, "fermata", {"type": "upright"})
            elif ch in _ARPEGGIO_CHARS:
                notations = note_el.find("notations")
                if notations is None or notations.find("arpeggiate") is None:
                    _insert_notation(note_el, "arpeggiate", {})
            elif ch in _MORDENT_CHARS:
                orn = _insert_ornament_container(note_el)
                if orn.find("mordent") is None:
                    etree.SubElement(orn, "mordent")


def _event_notes(note_el: etree._Element) -> List[etree._Element]:
    notes = [note_el]
    for sibling in note_el.itersiblings(tag="note"):
        if sibling.find("chord") is None:
            break
        notes.append(sibling)
    return notes


def _apply_glissandos(
    doc: EnigmaDocument,
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    spans: List[Tuple[int, int, etree._Element, etree._Element]] = []
    for rec in doc.others.of_tag("smartShape"):
        if not _is_score_record(rec) or rec.fields.get("shapeType") != "glissando":
            continue
        start_seg = _nested(rec, "startTermSeg")
        end_seg = _nested(rec, "endTermSeg")
        start_pt = _nested(start_seg, "endPt") if start_seg is not None else None
        end_pt = _nested(end_seg, "endPt") if end_seg is not None else None
        if start_pt is None or end_pt is None:
            continue
        s_inst = field_int(start_pt.fields.get("inst"))
        s_ent = field_int(start_pt.fields.get("entryNum"))
        e_ent = field_int(end_pt.fields.get("entryNum"))
        if s_inst is None or s_ent is None or e_ent is None:
            continue
        start = note_by_part_entry.get((f"P{s_inst}", s_ent))
        end = note_by_part_entry.get((f"P{s_inst}", e_ent))
        if start is None or end is None or end[0] <= start[0]:
            continue
        spans.append((start[0], end[0], start[1], end[1]))

    active: List[Tuple[int, int]] = []
    for start_ord, end_ord, start_note, end_note in sorted(spans, key=lambda item: (item[0], item[1])):
        active = [(end, num) for end, num in active if end > start_ord]
        num = _lowest_free({n for _, n in active})
        active.append((end_ord, num))
        _insert_notation(start_note, "slide", {"type": "start", "number": str(num)})
        _insert_notation(end_note, "slide", {"type": "stop", "number": str(num)})


_NOTEHEAD_GLYPH_MAP = {
    120: "x",
    79: "circle-x",
    88: "triangle",
    119: "diamond",
    148: "diamond",
    79 + 128: "circle-x",
}


def _insert_notehead(note_el: etree._Element, notehead: str) -> None:
    if note_el.find("notehead") is not None:
        return
    head = etree.Element("notehead")
    head.text = notehead
    insert_idx = len(note_el)
    for idx, child in enumerate(note_el):
        if child.tag in {"staff", "beam", "notations", "lyric"}:
            insert_idx = idx
            break
    note_el.insert(insert_idx, head)


def _insert_unpitched(note_el: etree._Element, harm_lev: int, notehead: Optional[str]) -> None:
    pitch = note_el.find("pitch")
    if pitch is None:
        return
    step = "CDEFGAB"[harm_lev % 7]
    octave = 4 + harm_lev // 7
    unpitched = etree.Element("unpitched")
    etree.SubElement(unpitched, "display-step").text = step
    etree.SubElement(unpitched, "display-octave").text = str(octave)
    note_el.replace(pitch, unpitched)
    if notehead is not None:
        _insert_notehead(note_el, notehead)


_DIATONIC_LETTERS = "CDEFGAB"
_LETTER_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_ALTER_TO_ACCIDENTAL = {
    -2: "flat-flat",
    -1: "flat",
    0: "natural",
    1: "sharp",
    2: "double-sharp",
}


def _respell_pitch_enharmonic(note_el: etree._Element) -> None:
    pitch_el = note_el.find("pitch")
    if pitch_el is None:
        return
    step = pitch_el.findtext("step")
    oct_str = pitch_el.findtext("octave")
    if step not in _LETTER_SEMITONES or oct_str is None:
        return
    octave = int(oct_str)
    alter = field_int(pitch_el.findtext("alter")) or 0
    midi = (octave + 1) * 12 + _LETTER_SEMITONES[step] + alter

    def _candidate(delta_steps: int) -> Tuple[str, int, int]:
        pos = octave * 7 + _DIATONIC_LETTERS.index(step) + delta_steps
        new_oct, idx = divmod(pos, 7)
        new_step = _DIATONIC_LETTERS[idx]
        new_alt = midi - ((new_oct + 1) * 12 + _LETTER_SEMITONES[new_step])
        return new_step, new_oct, new_alt

    if alter != 0:
        new_step, new_oct, new_alt = _candidate(1 if alter > 0 else -1)
    else:
        down = _candidate(-1)
        up = _candidate(1)
        new_step, new_oct, new_alt = down if abs(down[2]) < abs(up[2]) else up

    if abs(new_alt) > 2:
        return

    pitch_el.find("step").text = new_step
    alt_el = pitch_el.find("alter")
    if new_alt == 0:
        if alt_el is not None:
            pitch_el.remove(alt_el)
    else:
        if alt_el is None:
            alt_el = etree.Element("alter")
            pitch_el.insert(1, alt_el)
        alt_el.text = str(new_alt)
    pitch_el.find("octave").text = str(new_oct)

    acc_el = note_el.find("accidental")
    if acc_el is not None and new_alt in _ALTER_TO_ACCIDENTAL:
        acc_el.text = _ALTER_TO_ACCIDENTAL[new_alt]


def _apply_note_alters(
    doc: EnigmaDocument,
    locations: Dict[int, Tuple[EntryLocation, ...]],
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    for rec in doc.details.of_tag("noteAlter"):
        if not _is_score_record(rec):
            continue
        entnum = field_int(rec.attrs.get("entnum"))
        note_id = field_int(rec.fields.get("noteID")) or 1
        if entnum is None:
            continue
        alt_nhead = field_int(rec.fields.get("altNhead"))
        notehead = _NOTEHEAD_GLYPH_MAP.get(alt_nhead) if alt_nhead is not None else None
        enharmonic = "enharmonic" in rec.fields
        pct = field_int(rec.fields.get("percent"))
        if notehead is None and not enharmonic and pct is None:
            continue

        for loc in locations.get(entnum, ()):
            target = note_by_part_entry.get((f"P{loc.staff}", entnum))
            if target is None:
                continue
            notes_in_event = _event_notes(target[1])
            if not (1 <= note_id <= len(notes_in_event)):
                continue
            note_el = notes_in_event[note_id - 1]
            if notehead is not None:
                _insert_notehead(note_el, notehead)
            if enharmonic:
                _respell_pitch_enharmonic(note_el)
            if pct is not None:
                type_el = note_el.find("type")
                if type_el is not None:
                    if pct < 90:
                        type_el.set("size", "cue")
                    elif pct > 110:
                        type_el.set("size", "large")


def _apply_octave_clefs(root: etree._Element, doc: EnigmaDocument) -> None:
    clef_table = clef_definitions(doc)
    octave_clefs = {
        idx: _OCTAVE_CLEF_CHARS[cdef.clef_char]
        for idx, cdef in clef_table.items()
        if not cdef.is_shape and cdef.clef_char in _OCTAVE_CLEF_CHARS
    }
    if not octave_clefs:
        return

    defaults = default_clefs(doc)
    at_measure = clefs_by_measure(doc)
    for part in root.findall("part"):
        pid = part.attrib.get("id", "")
        if not pid.startswith("P"):
            continue
        staff_num = field_int(pid[1:])
        if staff_num is None:
            continue
        current = defaults.get(staff_num, 0)
        prev_emitted: Optional[int] = None
        for meas in part.findall("measure"):
            m_num = field_int(meas.attrib.get("number"))
            if m_num is None:
                continue
            current = at_measure.get((staff_num, m_num), current)
            if current != prev_emitted and current in octave_clefs:
                sign, line, oct_chg = octave_clefs[current]
                attrs = meas.find("attributes")
                if attrs is None:
                    attrs = etree.Element("attributes")
                    insert_at = 1 if (len(meas) and meas[0].tag == "barline" and meas[0].get("location") == "left") else 0
                    meas.insert(insert_at, attrs)
                clef = attrs.find("clef")
                if clef is None:
                    clef = etree.SubElement(attrs, "clef")
                else:
                    clef.clear()
                etree.SubElement(clef, "sign").text = sign
                etree.SubElement(clef, "line").text = str(line)
                etree.SubElement(clef, "clef-octave-change").text = str(oct_chg)
            prev_emitted = current


def _ensure_percussion_clef(attrs: etree._Element) -> None:
    clef = attrs.find("clef")
    if clef is None:
        clef = etree.SubElement(attrs, "clef")
    else:
        clef.clear()
    etree.SubElement(clef, "sign").text = "percussion"


def _apply_percussion(
    doc: EnigmaDocument,
    locations: Dict[int, Tuple[EntryLocation, ...]],
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    notes = percussion_notes(doc)
    parts_touched = {
        f"P{cmper}"
        for rec in doc.others.of_tag("staffSpec")
        if _is_score_record(rec) and rec.fields.get("notationStyle") == "percussion"
        for cmper in [field_int(rec.attrs.get("cmper"))]
        if cmper is not None
    }
    for (entnum, staff), perc_notes in notes.items():
        target = note_by_part_entry.get((f"P{staff}", entnum))
        if target is None:
            continue
        _, principal = target
        notes_in_event = _event_notes(principal)
        for note_el, perc in zip(notes_in_event, perc_notes):
            if perc is None or perc.appearance is None:
                continue
            note_type = note_el.findtext("type") or "quarter"
            if note_type == "whole":
                glyph = perc.appearance.whole_notehead
            elif note_type == "half":
                glyph = perc.appearance.half_notehead
            else:
                glyph = perc.appearance.closed_notehead
            _insert_unpitched(note_el, perc.appearance.harm_lev, _NOTEHEAD_GLYPH_MAP.get(glyph))
        parts_touched.add(f"P{staff}")

    if not parts_touched or not note_by_part_entry:
        return
    root = next(iter(note_by_part_entry.values()))[1].getroottree().getroot()
    for part in root.findall("part"):
        if part.attrib.get("id") not in parts_touched:
            continue
        attrs = part.find("measure/attributes")
        if attrs is not None:
            _ensure_percussion_clef(attrs)


def _apply_tuplet_notations(
    doc: EnigmaDocument,
    locations: Dict[int, Tuple[EntryLocation, ...]],
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    tuplets = tuplets_by_entry(doc)
    if not tuplets:
        return

    raw_defs_by_entry: Dict[int, List[Record]] = defaultdict(list)
    for rec in doc.details.of_tag("tupletDef"):
        if not _is_score_record(rec):
            continue
        ent = field_int(rec.attrs.get("entnum"))
        if ent is not None:
            raw_defs_by_entry[ent].append(rec)

    chain = entry_chain(doc)
    events_by_entry: Dict[int, List[Dict[str, str]]] = defaultdict(list)
    active: List[Tuple[int, int]] = []

    for entnum in chain.order:
        starting = tuplets.get(entnum, ())
        raw_defs = raw_defs_by_entry.get(entnum, [])
        for idx, tup in enumerate(starting):
            num = _lowest_free({n for _, n in active})
            active.append((tup.span, num))
            attrs: Dict[str, str] = {"type": "start", "number": str(num)}
            if idx < len(raw_defs):
                brack_style = raw_defs[idx].fields.get("brackStyle")
                if brack_style == "none":
                    attrs["bracket"] = "no"
                elif brack_style == "bracket":
                    attrs["bracket"] = "yes"
            events_by_entry[entnum].append(attrs)

        if entnum in chain.grace_notes:
            continue

        written = chain.written_edu.get(entnum, 0)
        next_active: List[Tuple[int, int]] = []
        stopping_nums: List[int] = []
        for remaining, num in active:
            left = remaining - written
            if left <= 0:
                stopping_nums.append(num)
            else:
                next_active.append((left, num))
        for num in reversed(stopping_nums):
            events_by_entry[entnum].append({"type": "stop", "number": str(num)})
        active = next_active

    for entnum, attrs_list in events_by_entry.items():
        for loc in locations.get(entnum, ()):
            target = note_by_part_entry.get((f"P{loc.staff}", entnum))
            if target is None:
                continue
            _, note_el = target
            for attrs in attrs_list:
                _insert_notation(note_el, "tuplet", attrs)


def _apply_direction_spans(
    spans: List[_DirectionSpan],
    measure_map: Dict[Tuple[str, int], etree._Element],
    divisions_by_part: Dict[str, int],
) -> None:
    by_part_kind: Dict[Tuple[str, str], List[_DirectionSpan]] = defaultdict(list)
    for span in spans:
        if (span.start.part_id, span.start.measure_num) not in measure_map:
            continue
        if (span.end.part_id, span.end.measure_num) not in measure_map:
            continue
        by_part_kind[(span.start.part_id, span.kind)].append(span)

    for (part_id, kind), part_spans in by_part_kind.items():
        divisions = divisions_by_part.get(part_id, 1)
        part_spans.sort(
            key=lambda s: (s.start.measure_num, s.start.edu, s.end.measure_num, s.end.edu)
        )
        active: List[Tuple[Tuple[int, int], int]] = []

        for span in part_spans:
            start_pos = (span.start.measure_num, span.start.edu)
            end_pos = (span.end.measure_num, span.end.edu)
            active = [(ep, n) for ep, n in active if ep > start_pos]
            num = _lowest_free({n for _, n in active})
            active.append((end_pos, num))

            start_meas = measure_map[(part_id, span.start.measure_num)]
            start_dir = etree.Element("direction", {"placement": span.placement})
            start_dt = etree.SubElement(start_dir, "direction-type")
            start_attrs = {"type": span.start_type, "number": str(num)}
            if span.size is not None:
                start_attrs["size"] = span.size
            etree.SubElement(start_dt, kind, start_attrs)
            start_off = _edu_to_divisions(span.start.edu, divisions)
            if start_off > 0:
                etree.SubElement(start_dir, "offset").text = str(start_off)
            _insert_direction_before_notes(start_meas, start_dir)

            end_meas = measure_map[(part_id, span.end.measure_num)]
            end_dir = etree.Element("direction", {"placement": span.placement})
            end_dt = etree.SubElement(end_dir, "direction-type")
            end_attrs = {"type": "stop", "number": str(num)}
            if span.size is not None:
                end_attrs["size"] = span.size
            etree.SubElement(end_dt, kind, end_attrs)
            end_off = _edu_to_divisions(span.end.edu, divisions)
            if end_off > 0:
                etree.SubElement(end_dir, "offset").text = str(end_off)
            _insert_direction_before_notes(end_meas, end_dir)


def _reference_measure_duration(meas_el: etree._Element) -> int:
    total = 0
    first_voice: Optional[str] = None
    for note_el in meas_el.findall("note"):
        if note_el.find("chord") is not None or note_el.find("grace") is not None:
            continue
        voice = note_el.findtext("voice") or "1"
        if first_voice is None:
            first_voice = voice
        if voice == first_voice:
            total += field_int(note_el.findtext("duration")) or 0
    return total


def _add_empty_staves(root: etree._Element, doc: EnigmaDocument) -> None:
    part_list = root.find("part-list")
    reference = root.find("part")
    if part_list is None or reference is None:
        return
    order = [staff for staff in staff_order(doc) if staff != RESERVED_STAFF]
    present = {part.attrib.get("id", "") for part in root.findall("part")}
    missing = [staff for staff in order if f"P{staff}" not in present]
    if not missing:
        return

    default_clef_ids = default_clefs(doc)
    clef_table = clef_definitions(doc)
    signs = {
        ClefSign.G: ("G", 2),
        ClefSign.F: ("F", 4),
        ClefSign.C: ("C", 3),
        ClefSign.SHAPE: ("percussion", None),
    }

    def _part_position(staff: int) -> int:
        for existing in root.findall("part"):
            pid = existing.attrib.get("id", "")
            if not pid.startswith("P"):
                continue
            other = field_int(pid[1:])
            if other is not None and other in order and order.index(other) > order.index(staff):
                return list(root).index(existing)
        return len(root)

    def _score_part_position(staff: int) -> int:
        for existing in part_list.findall("score-part"):
            pid = existing.attrib.get("id", "")
            if not pid.startswith("P"):
                continue
            other = field_int(pid[1:])
            if other is not None and other in order and order.index(other) > order.index(staff):
                return list(part_list).index(existing)
        return len(part_list)

    staff_specs = {
        cmper: rec
        for rec in doc.others.of_tag("staffSpec")
        if _is_score_record(rec)
        for cmper in [field_int(rec.attrs.get("cmper"))]
        if cmper is not None
    }
    first_meas_num = reference.find("measure").attrib.get("number")
    for staff in missing:
        part_id = f"P{staff}"
        part = etree.Element("part", {"id": part_id})
        score_part = etree.Element("score-part", {"id": part_id})
        etree.SubElement(score_part, "part-name").text = f"Staff {staff}"
        spec = staff_specs.get(staff)
        trans = read_transposition(spec) if spec is not None else None
        is_perc = spec is not None and spec.fields.get("notationStyle") == "percussion"
        for ref_meas in reference.findall("measure"):
            number = ref_meas.attrib.get("number")
            meas = etree.SubElement(part, "measure", {"number": number} if number else {})
            left_barline = ref_meas.find("barline[@location='left']")
            if left_barline is not None:
                meas.append(etree.fromstring(etree.tostring(left_barline)))
            ref_attrs = ref_meas.find("attributes")
            if ref_attrs is not None:
                attrs = etree.fromstring(etree.tostring(ref_attrs))
                for old_trans in attrs.findall("transpose"):
                    attrs.remove(old_trans)
                if trans is not None and trans.adjust:
                    kf = attrs.find("key/fifths")
                    if kf is not None and kf.text is not None:
                        kf.text = str(int(kf.text) + trans.adjust)
                if meas.get("number") == first_meas_num:
                    clef_id = default_clef_ids.get(staff, 0)
                    clef_def = clef_table.get(clef_id)
                    if is_perc:
                        _ensure_percussion_clef(attrs)
                    elif clef_def is not None and not clef_def.is_shape and clef_def.clef_char in _OCTAVE_CLEF_CHARS:
                        sign, line, oct_chg = _OCTAVE_CLEF_CHARS[clef_def.clef_char]
                        for old_clef in attrs.findall("clef"):
                            attrs.remove(old_clef)
                        clef = etree.SubElement(attrs, "clef")
                        etree.SubElement(clef, "sign").text = sign
                        etree.SubElement(clef, "line").text = str(line)
                        etree.SubElement(clef, "clef-octave-change").text = str(oct_chg)
                    elif clef_def is not None and clef_def.sign in signs:
                        sign, line = signs[clef_def.sign]
                        for old_clef in attrs.findall("clef"):
                            attrs.remove(old_clef)
                        clef = etree.SubElement(attrs, "clef")
                        etree.SubElement(clef, "sign").text = sign
                        if line is not None:
                            etree.SubElement(clef, "line").text = str(line)
                    if trans is not None and not trans.is_concert and doc.version != "mus":
                        octaves, steps = divmod(abs(trans.interval), 7)
                        sign_t = -1 if trans.interval >= 0 else 1
                        oct_chg = sign_t * octaves
                        semi = (7 * trans.adjust) % 12 + 12 * (trans.interval // 7)
                        tr_el = etree.SubElement(attrs, "transpose")
                        etree.SubElement(tr_el, "diatonic").text = str(sign_t * steps)
                        etree.SubElement(tr_el, "chromatic").text = str(-semi - 12 * oct_chg)
                        if oct_chg:
                            etree.SubElement(tr_el, "octave-change").text = str(oct_chg)
                meas.append(attrs)
            duration = _reference_measure_duration(ref_meas)
            if duration <= 0:
                divisions = field_int(ref_meas.findtext("attributes/divisions")) or 1
                duration = divisions * 4
            note = etree.SubElement(meas, "note")
            etree.SubElement(note, "rest", {"measure": "yes"})
            etree.SubElement(note, "duration").text = str(duration)
            etree.SubElement(note, "voice").text = "1"
            right_barline = ref_meas.find("barline[@location='right']")
            if right_barline is not None:
                meas.append(etree.fromstring(etree.tostring(right_barline)))
        root.insert(_part_position(staff), part)
        part_list.insert(_score_part_position(staff), score_part)


def _enhance_part_names(root: etree._Element, doc: EnigmaDocument) -> None:
    part_list = root.find("part-list")
    if part_list is None:
        return

    staff_specs = {
        cmper: rec
        for rec in doc.others.of_tag("staffSpec")
        if _is_score_record(rec)
        for cmper in [field_int(rec.attrs.get("cmper"))]
        if cmper is not None
    }
    for sp in part_list.findall("score-part"):
        pid = sp.get("id", "")
        if not pid.startswith("P"):
            continue
        staff_num = field_int(pid[1:])
        if staff_num is None or staff_num not in staff_specs:
            continue
        spec = staff_specs[staff_num]
        full = _resolved_text_block(doc, spec.fields.get("fullName"))
        abbr = _resolved_text_block(doc, spec.fields.get("abbrvName"))
        info = instrument_info(spec.fields.get("instUuid"))
        if not full and info is not None:
            full = info[0]
        if full:
            pn = sp.find("part-name")
            if pn is not None:
                pn.text = full
        if abbr and sp.find("part-abbreviation") is None:
            pa = etree.Element("part-abbreviation")
            pa.text = abbr
            pn = sp.find("part-name")
            idx = list(sp).index(pn) + 1 if pn is not None else len(sp)
            sp.insert(idx, pa)
        if info is not None and sp.find("score-instrument") is None:
            inst_id = f"{pid}-I1"
            score_inst = etree.Element("score-instrument", {"id": inst_id})
            etree.SubElement(score_inst, "instrument-name").text = full or info[0]
            etree.SubElement(score_inst, "instrument-sound").text = info[1]
            midi_inst = etree.Element("midi-instrument", {"id": inst_id})
            etree.SubElement(midi_inst, "midi-channel").text = "1"
            insert_idx = len(sp)
            for idx, child in enumerate(sp):
                if child.tag == "part-group":
                    insert_idx = idx
                    break
            sp.insert(insert_idx, score_inst)
            sp.insert(insert_idx + 1, midi_inst)


def _insert_note_staff(note_el: etree._Element, staff_num: int) -> None:
    if note_el.find("staff") is not None:
        return
    insert_idx = len(note_el)
    for idx, child in enumerate(note_el):
        if child.tag not in _NOTE_BEFORE_STAFF:
            insert_idx = idx
            break
    el = etree.Element("staff")
    el.text = str(staff_num)
    note_el.insert(insert_idx, el)


def _insert_direction_staff(dir_el: etree._Element, staff_num: int) -> None:
    if dir_el.find("staff") is not None:
        return
    insert_idx = len(dir_el)
    for idx, child in enumerate(dir_el):
        if child.tag == "sound":
            insert_idx = idx
            break
    el = etree.Element("staff")
    el.text = str(staff_num)
    dir_el.insert(insert_idx, el)


def _insert_staves_count(attrs_el: etree._Element, count: int) -> None:
    if attrs_el.find("staves") is not None:
        return
    insert_idx = len(attrs_el)
    for idx, child in enumerate(attrs_el):
        if child.tag not in _ATTR_BEFORE_STAVES:
            insert_idx = idx
            break
    el = etree.Element("staves")
    el.text = str(count)
    attrs_el.insert(insert_idx, el)


def _measure_cursor_offset(meas_el: etree._Element) -> int:
    cursor = 0
    for child in meas_el:
        if child.tag == "note" and child.find("chord") is None:
            cursor += field_int(child.findtext("duration")) or 0
        elif child.tag == "forward":
            cursor += field_int(child.findtext("duration")) or 0
        elif child.tag == "backup":
            cursor -= field_int(child.findtext("duration")) or 0
    return max(0, cursor)


def _merge_brace_grand_staves(root: etree._Element, doc: EnigmaDocument) -> Dict[int, Tuple[str, int]]:
    merged_staff_map: Dict[int, Tuple[str, int]] = {}
    part_list = root.find("part-list")
    if part_list is None:
        return merged_staff_map

    parts_by_id = {p.attrib["id"]: p for p in root.findall("part")}
    part_ids_order = [p.attrib["id"] for p in root.findall("part")]
    index_of = {pid: idx for idx, pid in enumerate(part_ids_order)}

    raw_groups_by_staves: Dict[Tuple[int, ...], str] = {}
    for rec in doc.details.of_tag("staffGroup"):
        if not _is_score_record(rec):
            continue
        bracket = _nested(rec, "bracket")
        if bracket is None or bracket.fields.get("id") != "3":
            continue
        s_inst = field_int(rec.fields.get("startInst"))
        e_inst = field_int(rec.fields.get("endInst"))
        if s_inst is None or e_inst is None or e_inst <= s_inst:
            continue
        name = _resolved_text_block(doc, rec.fields.get("fullID"))
        raw_groups_by_staves[tuple(range(s_inst, e_inst + 1))] = name

    multi_staff_pairs = {
        (s1, s2)
        for rec in doc.others.of_tag("multiStaffInstGroup")
        if _is_score_record(rec)
        for s1 in [field_int(rec.fields.get("staffNum1"))]
        for s2 in [field_int(rec.fields.get("staffNum2"))]
        if s1 is not None and s2 is not None
    }
    staff_specs = {
        cmper: rec
        for rec in doc.others.of_tag("staffSpec")
        if _is_score_record(rec)
        for cmper in [field_int(rec.attrs.get("cmper"))]
        if cmper is not None
    }

    for group in staff_groups(doc):
        if group.symbol != "brace" or len(group.staves) != 2:
            continue
        group_name_candidate = raw_groups_by_staves.get(group.staves) or group.name or ""
        unnamed_pair = all(
            not _resolved_text_block(doc, staff_specs.get(s).fields.get("fullName"))
            if s in staff_specs
            else False
            for s in group.staves
        )
        if group.staves not in multi_staff_pairs and not (group_name_candidate and unnamed_pair):
            continue
        member_ids = [f"P{s}" for s in group.staves]
        if any(pid not in parts_by_id for pid in member_ids):
            continue
        indices = [index_of[pid] for pid in member_ids]
        if indices != list(range(indices[0], indices[0] + len(indices))):
            continue

        member_parts = [parts_by_id[pid] for pid in member_ids]
        unified_divs = 1
        for mp in member_parts:
            d = field_int(mp.findtext("measure/attributes/divisions")) or 1
            unified_divs = math.lcm(unified_divs, d)
        for mp in member_parts:
            _scale_part_divisions(mp, [], min_divisions=unified_divs)

        primary_id = member_ids[0]
        primary_part = member_parts[0]
        group_name = raw_groups_by_staves.get(group.staves) or group.name or ""
        if not group_name:
            spec = staff_specs.get(group.staves[0])
            if spec is not None:
                info = instrument_info(spec.fields.get("instUuid"))
                if info is not None:
                    group_name = info[0]

        sp_by_id = {sp.get("id"): sp for sp in part_list.findall("score-part")}
        primary_sp = sp_by_id.get(primary_id)
        if primary_sp is not None and group_name:
            pn = primary_sp.find("part-name")
            if pn is not None:
                pn.text = group_name

        # Remove the <part-group> start/stop wrapping exclusively these member_ids
        pl_children = list(part_list)
        member_set = set(member_ids)
        for idx, child in enumerate(pl_children):
            if child.tag == "part-group" and child.get("type") == "start":
                gnum = child.get("number")
                end_idx = None
                contained_sps = []
                for j in range(idx + 1, len(pl_children)):
                    c2 = pl_children[j]
                    if c2.tag == "score-part":
                        contained_sps.append(c2.get("id"))
                    elif c2.tag == "part-group" and c2.get("type") == "stop" and c2.get("number") == gnum:
                        end_idx = j
                        break
                if end_idx is not None and contained_sps == member_ids:
                    part_list.remove(child)
                    part_list.remove(pl_children[end_idx])
                    break

        for pid in member_ids[1:]:
            sp = sp_by_id.get(pid)
            if sp is not None and sp in part_list:
                part_list.remove(sp)

        # Merge measure contents across staves into primary_part
        measures_by_staff = [mp.findall("measure") for mp in member_parts]
        meas_count = min(len(ms) for ms in measures_by_staff)
        for m_idx in range(meas_count):
            primary_meas = measures_by_staff[0][m_idx]
            staff_measures = [ms[m_idx] for ms in measures_by_staff]

            # Update attributes on primary_meas
            attrs = primary_meas.find("attributes")
            if m_idx == 0 and attrs is not None:
                _insert_staves_count(attrs, len(member_parts))

            # Collect clefs across all staves for this measure
            extra_clefs: List[Tuple[int, etree._Element]] = []
            for staff_num, sm in enumerate(staff_measures, start=1):
                s_attrs = sm.find("attributes")
                if s_attrs is None:
                    continue
                clef = s_attrs.find("clef")
                if clef is not None:
                    clef.set("number", str(staff_num))
                    if staff_num > 1:
                        extra_clefs.append((staff_num, clef))

            if extra_clefs:
                if attrs is None:
                    attrs = etree.Element("attributes")
                    insert_at = 1 if (len(primary_meas) and primary_meas[0].tag == "barline" and primary_meas[0].get("location") == "left") else 0
                    primary_meas.insert(insert_at, attrs)
                for _snum, clef in extra_clefs:
                    attrs.append(clef)

            right_barline = None
            for child in list(primary_meas):
                if child.tag == "barline" and child.get("location") == "right":
                    right_barline = child
                    primary_meas.remove(child)

            for child in primary_meas:
                if child.tag == "note":
                    _insert_note_staff(child, 1)
                elif child.tag == "direction":
                    _insert_direction_staff(child, 1)

            prev_dur = _measure_cursor_offset(primary_meas)
            for staff_num, sm in enumerate(staff_measures[1:], start=2):
                if prev_dur > 0:
                    backup = etree.SubElement(primary_meas, "backup")
                    etree.SubElement(backup, "duration").text = str(prev_dur)
                voice_offset = (staff_num - 1) * 4
                for child in list(sm):
                    if child.tag in {"barline", "attributes"}:
                        continue
                    if child.tag == "note":
                        v_el = child.find("voice")
                        if v_el is not None and v_el.text:
                            v_num = field_int(v_el.text)
                            if v_num is not None:
                                v_el.text = str(v_num + voice_offset)
                        _insert_note_staff(child, staff_num)
                    elif child.tag == "direction":
                        v_el = child.find("voice")
                        if v_el is not None and v_el.text:
                            v_num = field_int(v_el.text)
                            if v_num is not None:
                                v_el.text = str(v_num + voice_offset)
                        _insert_direction_staff(child, staff_num)
                    primary_meas.append(child)
                prev_dur = _measure_cursor_offset(sm)

            if right_barline is not None:
                primary_meas.append(right_barline)

        for mp in member_parts[1:]:
            root.remove(mp)
        for local_idx, enigma_staff in enumerate(group.staves, start=1):
            merged_staff_map[enigma_staff] = (primary_id, local_idx)

    return merged_staff_map


def _enhance_metronomes(root: etree._Element, doc: EnigmaDocument) -> None:
    metronome_map: Dict[str, Tuple[str, str, bool, int, float]] = {}
    for rec in doc.texts.of_tag("expression"):
        if not _is_score_record(rec) or not rec.text:
            continue
        match = _METRONOME_FONT_RE.search(rec.text)
        if not match:
            continue
        unit_info = _METRONOME_UNIT_MAP.get(match.group("unit").lower())
        if unit_info is None:
            continue
        beat_unit, quarter_mult = unit_info
        dotted = match.group("dot") is not None
        bpm = int(match.group("bpm"))
        if bpm <= 0:
            continue
        quarter_bpm = round(bpm * quarter_mult * (1.5 if dotted else 1.0), 2)
        clean_words = plain_text(rec.text[: match.start()])
        raw_plain = plain_text(rec.text)
        if raw_plain:
            metronome_map[raw_plain] = (clean_words, beat_unit, dotted, bpm, quarter_bpm)

    if not metronome_map:
        return

    for direction in root.findall(".//direction"):
        words_el = direction.find("direction-type/words")
        if words_el is None or not words_el.text:
            continue
        parsed = metronome_map.get(words_el.text.strip())
        if parsed is None:
            continue
        clean_words, beat_unit, dotted, bpm, quarter_bpm = parsed
        words_dt = words_el.getparent()
        if clean_words:
            words_el.text = clean_words
        else:
            direction.remove(words_dt)

        metro_dt = etree.Element("direction-type")
        metro = etree.SubElement(metro_dt, "metronome")
        etree.SubElement(metro, "beat-unit").text = beat_unit
        if dotted:
            etree.SubElement(metro, "beat-unit-dot")
        etree.SubElement(metro, "per-minute").text = str(bpm)

        insert_idx = list(direction).index(words_dt) + 1 if words_dt in direction else 0
        direction.insert(insert_idx, metro_dt)
        if direction.find("sound") is None:
            sound_val = str(int(quarter_bpm)) if quarter_bpm == int(quarter_bpm) else str(quarter_bpm)
            etree.SubElement(direction, "sound", {"tempo": sound_val})


def enhance_musicxml_tree(
    tree: etree._ElementTree,
    doc: EnigmaDocument,
    locations: Dict[int, Tuple[EntryLocation, ...]],
    entry_beats: Dict[Tuple[int, int, int, int], float],
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
    composite_timesigs: Optional[Dict[int, List[Tuple[str, int]]]] = None,
    key_wrap_overrides: Optional[Dict[int, List[KeyWrapOverride]]] = None,
) -> None:
    root = tree.getroot()
    apply_key_wrap_overrides(root, doc, key_wrap_overrides or {})
    apply_chromatic_transpositions(root, doc)
    _apply_octave_clefs(root, doc)
    apply_time_signatures_and_barlines(root, doc, composite_timesigs or {})
    apply_mid_measure_clefs(root, doc)
    _add_empty_staves(root, doc)
    parts = root.findall("part")
    part_ids = [p.attrib["id"] for p in parts]
    measure_map: Dict[Tuple[str, int], etree._Element] = {}
    for part in parts:
        pid = part.attrib["id"]
        for meas in part.findall("measure"):
            m_num = field_int(meas.attrib.get("number"))
            if m_num is not None:
                measure_map[(pid, m_num)] = meas

    beat_lookup = _build_entry_beat_lookup(entry_beats)
    expr_timings = _collect_expression_timings(doc, part_ids)
    direction_spans = _collect_direction_spans(doc, beat_lookup)
    jumps = jumps_by_measure(doc)

    edus_by_part: Dict[str, List[int]] = defaultdict(list)
    for (pid, _m), entries in expr_timings.items():
        for edu, _layer in entries:
            if edu > 0:
                edus_by_part[pid].append(edu)
    for span in direction_spans:
        if span.start.edu > 0:
            edus_by_part[span.start.part_id].append(span.start.edu)
        if span.end.edu > 0:
            edus_by_part[span.end.part_id].append(span.end.edu)

    divisions_by_part: Dict[str, int] = {}
    for part in parts:
        pid = part.attrib["id"]
        divisions_by_part[pid] = _scale_part_divisions(part, edus_by_part.get(pid, []))

    for (pid, m_num), entries in expr_timings.items():
        meas_el = measure_map.get((pid, m_num))
        if meas_el is None:
            continue
        skip = len(jumps.get(m_num, ()))
        dir_els = meas_el.findall("direction")[skip:]
        divisions = divisions_by_part.get(pid, 1)
        for dir_el, (edu, layer) in zip(dir_els, entries):
            off = _edu_to_divisions(edu, divisions)
            if off > 0 and dir_el.find("offset") is None:
                etree.SubElement(dir_el, "offset").text = str(off)
            if layer is not None and layer > 0 and dir_el.find("voice") is None:
                etree.SubElement(dir_el, "voice").text = str(layer)

    _apply_direction_spans(direction_spans, measure_map, divisions_by_part)
    _apply_slurs(doc, note_by_part_entry)
    _apply_glissandos(doc, note_by_part_entry)
    _apply_trills(doc, beat_lookup, locations, measure_map, divisions_by_part)
    _apply_extra_articulations(doc, locations, note_by_part_entry)
    _apply_note_alters(doc, locations, note_by_part_entry)
    _apply_percussion(doc, locations, note_by_part_entry)
    _apply_tuplet_notations(doc, locations, note_by_part_entry)
    apply_chorus_section_lyrics(doc, note_by_part_entry)
    apply_repeat_ending_texts(root, doc)
    _enhance_part_names(root, doc)
    _enhance_metronomes(root, doc)
    apply_repeat_jumps_and_symbols(root, doc)
    merged_staff_map = _merge_brace_grand_staves(root, doc)
    apply_cross_staff(root, doc, note_by_part_entry, merged_staff_map)
    apply_chord_symbols(root, doc, merged_staff_map)
    apply_pickup_measures(root)

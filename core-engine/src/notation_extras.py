from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from finale_file_parser.enigma.document import (
    DetailsPool,
    EnigmaDocument,
    EntriesPool,
    OthersPool,
    Record,
    field_int,
)
from finale_file_parser.enigma.clef import ClefSign, clef_definitions
from finale_file_parser.enigma.key import decode_key
from finale_file_parser.enigma.location import effective_keys, locate_entries
from finale_file_parser.enigma.lyrics import LyricKind, lyrics_by_entry
from finale_file_parser.enigma.music import Note, read_entry
from finale_file_parser.enigma.pitch import StaffTransposition, read_transposition, spell_note
from finale_file_parser.enigma.text import plain_text
from finale_file_parser.enigma.timesig import TimeSignature as EnigmaTimeSignature
from finale_file_parser.enigma.timesig import read_time_signature
from finale_file_parser.enigma.tuplet import entry_chain, sounded_durations, tuplets_by_entry
from lxml import etree

_EDU_PER_QUARTER = 1024

_CHORD_INTERVAL_KINDS: Dict[Tuple[int, ...], str] = {
    (4, 7): "major",
    (3, 7): "minor",
    (4, 8): "augmented",
    (3, 6): "diminished",
    (4, 7, 10): "dominant",
    (4, 7, 11): "major-seventh",
    (3, 7, 10): "minor-seventh",
    (3, 6, 9): "diminished-seventh",
    (4, 8, 10): "augmented-seventh",
    (3, 6, 10): "half-diminished",
    (3, 7, 11): "major-minor",
    (4, 7, 9): "major-sixth",
    (3, 7, 9): "minor-sixth",
    (2, 4, 7, 10): "dominant-ninth",
    (2, 4, 7, 11): "major-ninth",
    (2, 3, 7, 10): "minor-ninth",
    (2, 4, 5, 7, 10): "dominant-11th",
    (2, 4, 5, 7, 11): "major-11th",
    (2, 3, 5, 7, 10): "minor-11th",
    (2, 4, 5, 7, 9, 10): "dominant-13th",
    (2, 4, 5, 7, 9, 11): "major-13th",
    (2, 3, 5, 7, 9, 10): "minor-13th",
    (2, 7): "suspended-second",
    (5, 7): "suspended-fourth",
    (7,): "power",
}


@dataclass(frozen=True)
class Voice2Segment:
    staff: int
    measure: int
    layer: int
    start_edu: int
    entnums: Tuple[int, ...]
    synthetic_measure: int


def _is_score_record(record: Record) -> bool:
    return "part" not in record.attrs


def _record_flag(record: Record, name: str) -> bool:
    return name in record.fields


def compute_entry_beat_offsets_with_v2(
    doc: EnigmaDocument,
) -> Dict[Tuple[int, int, int, int], float]:
    locations = locate_entries(doc)
    chain = entry_chain(doc)
    sounded = sounded_durations(chain, tuplets_by_entry(doc))
    records = {int(r.attrs["entnum"]): r for r in doc.entries.of_tag("entry")}

    by_cell_layer: Dict[Tuple[int, int, int], List[int]] = defaultdict(list)
    for entnum in chain.order:
        for loc in locations.get(entnum, ()):
            by_cell_layer[(loc.staff, loc.measure, loc.layer)].append(entnum)

    offsets: Dict[Tuple[int, int, int, int], float] = {}
    for (staff, measure, layer), entnums in by_cell_layer.items():
        v1_elapsed = 0.0
        v2_elapsed = 0.0
        in_v2 = False
        last_v1_start = 0.0
        for entnum in entnums:
            rec = records.get(entnum)
            is_v2 = rec is not None and _record_flag(rec, "v2")
            if is_v2:
                if not in_v2:
                    v2_elapsed = last_v1_start
                    in_v2 = True
                offsets[(entnum, staff, measure, layer)] = round(v2_elapsed / _EDU_PER_QUARTER, 4)
                v2_elapsed += float(sounded[entnum])
            else:
                in_v2 = False
                last_v1_start = v1_elapsed
                offsets[(entnum, staff, measure, layer)] = round(v1_elapsed / _EDU_PER_QUARTER, 4)
                v1_elapsed += float(sounded[entnum])
    return offsets


def split_voice2_document(
    doc: EnigmaDocument,
) -> Tuple[EnigmaDocument, Optional[EnigmaDocument], List[Voice2Segment]]:
    records_by_num = {int(r.attrs["entnum"]): r for r in doc.entries.of_tag("entry")}
    if not any("v2" in r.fields for r in records_by_num.values()):
        return doc, None, []

    locations = locate_entries(doc)
    chain = entry_chain(doc)
    sounded = sounded_durations(chain, tuplets_by_entry(doc))

    by_cell_layer: Dict[Tuple[int, int, int], List[int]] = defaultdict(list)
    for entnum in chain.order:
        for loc in locations.get(entnum, ()):
            by_cell_layer[(loc.staff, loc.measure, loc.layer)].append(entnum)

    v1_chains: Dict[Tuple[int, int, int], List[int]] = {}
    v2_segments: List[Voice2Segment] = []
    v2_entnums: set[int] = set()
    synth_meas_num = 1

    for (staff, measure, layer), entnums in sorted(by_cell_layer.items()):
        v1_list: List[int] = []
        v1_elapsed = 0
        last_v1_start = 0
        cur_v2: List[int] = []
        cur_v2_start = 0

        for entnum in entnums:
            rec = records_by_num[entnum]
            if "v2" in rec.fields:
                v2_entnums.add(entnum)
                if not cur_v2:
                    cur_v2_start = last_v1_start
                cur_v2.append(entnum)
            else:
                if cur_v2:
                    v2_segments.append(
                        Voice2Segment(
                            staff=staff,
                            measure=measure,
                            layer=layer,
                            start_edu=cur_v2_start,
                            entnums=tuple(cur_v2),
                            synthetic_measure=synth_meas_num,
                        )
                    )
                    synth_meas_num += 1
                    cur_v2 = []
                last_v1_start = v1_elapsed
                v1_elapsed += int(round(float(sounded[entnum])))
                v1_list.append(entnum)

        if cur_v2:
            v2_segments.append(
                Voice2Segment(
                    staff=staff,
                    measure=measure,
                    layer=layer,
                    start_edu=cur_v2_start,
                    entnums=tuple(cur_v2),
                    synthetic_measure=synth_meas_num,
                )
            )
            synth_meas_num += 1
        v1_chains[(staff, measure, layer)] = v1_list

    if not v2_segments:
        return doc, None, []

    # Build v1_doc with v2 entries removed from frameSpec chains, entries, and v2-only tupletDefs
    v1_next_prev: Dict[int, Tuple[int, int]] = {}
    v1_frame_bounds: Dict[Tuple[int, int, int], Tuple[int, int]] = {}
    for key, ent_list in v1_chains.items():
        if ent_list:
            v1_frame_bounds[key] = (ent_list[0], ent_list[-1])
            for idx, ent in enumerate(ent_list):
                prev_e = ent_list[idx - 1] if idx > 0 else 0
                next_e = ent_list[idx + 1] if idx + 1 < len(ent_list) else 0
                v1_next_prev[ent] = (prev_e, next_e)

    # Map (staff, measure, layer) -> frameSpec cmper
    frame_to_key: Dict[int, Tuple[int, int, int]] = {}
    for rec in doc.details.of_tag("gfhold"):
        if not _is_score_record(rec):
            continue
        staff = field_int(rec.attrs.get("cmper1"))
        measure = field_int(rec.attrs.get("cmper2"))
        if staff is None or measure is None:
            continue
        for layer in range(1, 5):
            f_cmper = field_int(rec.fields.get(f"frame{layer}"))
            if f_cmper is not None and f_cmper > 0:
                frame_to_key[f_cmper] = (staff, measure, layer)

    v1_others: List[Record] = []
    for rec in doc.others.records:
        if rec.tag == "frameSpec" and _is_score_record(rec):
            cmper = field_int(rec.attrs.get("cmper"))
            if cmper in frame_to_key and "startEntry" in rec.fields:
                key = frame_to_key[cmper]
                if key in v1_frame_bounds:
                    s_e, e_e = v1_frame_bounds[key]
                    fields = dict(rec.fields)
                    fields["startEntry"] = str(s_e)
                    fields["endEntry"] = str(e_e)
                    rec = replace(rec, fields=fields)
                else:
                    continue
        v1_others.append(rec)

    v1_entries: List[Record] = []
    for rec in doc.entries.records:
        entnum = field_int(rec.attrs.get("entnum"))
        if entnum in v2_entnums:
            continue
        if entnum in v1_next_prev:
            prev_e, next_e = v1_next_prev[entnum]
            attrs = dict(rec.attrs)
            attrs["prev"] = str(prev_e)
            attrs["next"] = str(next_e)
            rec = replace(rec, attrs=attrs)
        if "controller" in rec.fields:
            fields = {k: v for k, v in rec.fields.items() if k != "controller"}
            rec = replace(rec, fields=fields)
        v1_entries.append(rec)

    v1_details = [
        rec
        for rec in doc.details.records
        if not (
            rec.tag == "tupletDef"
            and _is_score_record(rec)
            and field_int(rec.attrs.get("entnum")) in v2_entnums
        )
    ]

    v1_doc = EnigmaDocument(
        version=doc.version,
        header=doc.header,
        mappings=doc.mappings,
        options=doc.options,
        others=OthersPool(tuple(v1_others)),
        details=DetailsPool(tuple(v1_details)),
        entries=EntriesPool(tuple(v1_entries)),
        texts=doc.texts,
    )

    # Build v2_doc with one synthetic measure per segment so build_score handles all spelling, beams, tuplets, lyrics, artics
    keys = effective_keys(doc)
    v2_others: List[Record] = [
        rec
        for rec in doc.others.records
        if rec.tag in {"staffSpec", "instUsed", "articDef"} and _is_score_record(rec)
    ]
    v2_details: List[Record] = [
        rec
        for rec in doc.details.records
        if rec.tag in {"tupletDef", "articAssign", "lyrDataVerse"} and _is_score_record(rec)
    ]
    v2_next_prev: Dict[int, Tuple[int, int]] = {}
    for seg_idx, seg in enumerate(v2_segments, start=1):
        m_key = keys.get(seg.measure, 0)
        meas_fields: Dict[str, object] = {"beats": "4", "divbeat": "1024"}
        if m_key != 0:
            meas_fields["keySig"] = Record("keySig", {}, "", {"key": str(m_key)})
        v2_others.append(Record("measSpec", {"cmper": str(seg.synthetic_measure)}, "", meas_fields))
        v2_others.append(
            Record(
                "frameSpec",
                {"cmper": str(seg_idx), "inci": "0"},
                "",
                {"startEntry": str(seg.entnums[0]), "endEntry": str(seg.entnums[-1])},
            )
        )
        v2_details.append(
            Record(
                "gfhold",
                {"cmper1": str(seg.staff), "cmper2": str(seg.synthetic_measure)},
                "",
                {"clefID": "0", "frame1": str(seg_idx)},
            )
        )
        for idx, ent in enumerate(seg.entnums):
            prev_e = seg.entnums[idx - 1] if idx > 0 else 0
            next_e = seg.entnums[idx + 1] if idx + 1 < len(seg.entnums) else 0
            v2_next_prev[ent] = (prev_e, next_e)

    v2_entries: List[Record] = []
    for rec in doc.entries.records:
        entnum = field_int(rec.attrs.get("entnum"))
        if entnum not in v2_entnums:
            continue
        prev_e, next_e = v2_next_prev[entnum]
        attrs = dict(rec.attrs)
        attrs["prev"] = str(prev_e)
        attrs["next"] = str(next_e)
        fields = {k: v for k, v in rec.fields.items() if k != "v2"}
        v2_entries.append(replace(rec, attrs=attrs, fields=fields))

    v2_doc = EnigmaDocument(
        version=doc.version,
        header=doc.header,
        mappings=doc.mappings,
        options=doc.options,
        others=OthersPool(tuple(v2_others)),
        details=DetailsPool(tuple(v2_details)),
        entries=EntriesPool(tuple(v2_entries)),
        texts=doc.texts,
    )

    return v1_doc, v2_doc, v2_segments


def apply_cross_staff(
    root: etree._Element,
    doc: EnigmaDocument,
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
    merged_staff_map: Dict[int, Tuple[str, int]],
) -> None:
    if not merged_staff_map:
        return
    for rec in doc.details.of_tag("crossStaff"):
        if not _is_score_record(rec):
            continue
        entnum = field_int(rec.attrs.get("entnum"))
        note_id = field_int(rec.fields.get("noteID")) or 1
        target_enigma_staff = field_int(rec.fields.get("instrument"))
        if entnum is None or target_enigma_staff is None or target_enigma_staff not in merged_staff_map:
            continue
        target_part_id, target_local_staff = merged_staff_map[target_enigma_staff]
        # Find the entry in any constituent staff that lives in the same merged part
        for enigma_staff, (part_id, _local_staff) in merged_staff_map.items():
            if part_id != target_part_id:
                continue
            found = note_by_part_entry.get((f"P{enigma_staff}", entnum))
            if found is None:
                continue
            principal = found[1]
            notes_in_event = [principal]
            for sib in principal.itersiblings(tag="note"):
                if sib.find("chord") is None:
                    break
                notes_in_event.append(sib)
            if 1 <= note_id <= len(notes_in_event):
                staff_el = notes_in_event[note_id - 1].find("staff")
                if staff_el is not None:
                    staff_el.text = str(target_local_staff)
            break


def apply_pickup_measures(root: etree._Element) -> None:
    parts = root.findall("part")
    if not parts:
        return

    first_measures: List[etree._Element] = []
    non_empty_durations: List[int] = []
    expected_duration: Optional[int] = None

    for part in parts:
        first_meas = part.find("measure")
        if first_meas is None:
            return
        first_measures.append(first_meas)
        attrs = first_meas.find("attributes")
        if attrs is not None and expected_duration is None:
            divs = field_int(attrs.findtext("divisions"))
            beats = field_int(attrs.findtext("time/beats"))
            beat_type = field_int(attrs.findtext("time/beat-type"))
            if divs and beats and beat_type:
                expected_duration = (beats * 4 * divs) // beat_type

        notes = first_meas.findall("note")
        is_only_measure_rest = (
            len(notes) == 1
            and notes[0].find("rest") is not None
            and notes[0].find("rest").get("measure") == "yes"
        )
        if not is_only_measure_rest:
            dur = 0
            first_voice: Optional[str] = None
            for n in notes:
                if n.find("chord") is not None or n.find("grace") is not None:
                    continue
                v = n.findtext("voice") or "1"
                if first_voice is None:
                    first_voice = v
                if v == first_voice:
                    dur += field_int(n.findtext("duration")) or 0
            if dur > 0:
                non_empty_durations.append(dur)

    if expected_duration is None or not non_empty_durations:
        return
    pickup_dur = non_empty_durations[0]
    if not (0 < pickup_dur < expected_duration):
        return
    if any(d != pickup_dur for d in non_empty_durations):
        return

    for meas in first_measures:
        meas.set("implicit", "yes")
        notes = meas.findall("note")
        if len(notes) == 1 and notes[0].find("rest") is not None and notes[0].find("rest").get("measure") == "yes":
            dur_el = notes[0].find("duration")
            if dur_el is not None:
                dur_el.text = str(pickup_dur)


def apply_repeat_jumps_and_symbols(root: etree._Element, doc: EnigmaDocument) -> None:
    top_part = root.find("part")
    if top_part is None:
        return

    raw_texts: Dict[int, str] = {}
    for rec in doc.others.of_tag("textRepeatText"):
        if not _is_score_record(rec):
            continue
        cmper = field_int(rec.attrs.get("cmper"))
        raw = rec.fields.get("rptText")
        if cmper is not None and isinstance(raw, str):
            raw_texts[cmper] = plain_text(raw).strip()

    assigns_by_meas: Dict[int, List[Tuple[str, str]]] = defaultdict(list)
    for rec in doc.others.of_tag("textRepeatAssign"):
        if not _is_score_record(rec) or _record_flag(rec, "hidden"):
            continue
        meas_num = field_int(rec.attrs.get("cmper"))
        repnum = field_int(rec.fields.get("repnum"))
        if meas_num is None or repnum is None:
            continue
        text = raw_texts.get(repnum, "")
        action = rec.fields.get("action")
        action_str = action if isinstance(action, str) else ""
        if text or action_str:
            assigns_by_meas[meas_num].append((text, action_str))

    if not assigns_by_meas:
        return

    meas_map = {
        field_int(m.attrib.get("number")): m
        for m in top_part.findall("measure")
        if field_int(m.attrib.get("number")) is not None
    }

    for meas_num, items in assigns_by_meas.items():
        meas_el = meas_map.get(meas_num)
        if meas_el is None:
            continue
        existing_dirs = [d for d in meas_el.findall("direction") if d.find("direction-type/words") is not None]
        for text, action in items:
            lower = text.lower()
            matched_dir = next(
                (d for d in existing_dirs if (d.findtext("direction-type/words") or "").strip() == text),
                None,
            )
            if text in {"%", "§"} or "segno" in lower and "d.s." not in lower:
                target_dir = matched_dir
                if target_dir is None:
                    target_dir = etree.Element("direction", {"placement": "above"})
                    _insert_dir_before_notes(meas_el, target_dir)
                else:
                    target_dir.remove(target_dir.find("direction-type"))
                dt = etree.Element("direction-type")
                etree.SubElement(dt, "segno")
                target_dir.insert(0, dt)
                if target_dir.find("sound") is None:
                    etree.SubElement(target_dir, "sound", {"segno": "segno"})
                continue

            if text in {"Þ", "Ø", "O"} or lower == "coda":
                target_dir = matched_dir
                if target_dir is None:
                    target_dir = etree.Element("direction", {"placement": "above"})
                    _insert_dir_before_notes(meas_el, target_dir)
                else:
                    target_dir.remove(target_dir.find("direction-type"))
                dt = etree.Element("direction-type")
                etree.SubElement(dt, "coda")
                target_dir.insert(0, dt)
                if target_dir.find("sound") is None:
                    etree.SubElement(target_dir, "sound", {"coda": "coda"})
                continue

            if matched_dir is None:
                continue
            sound = matched_dir.find("sound")
            if sound is None:
                sound_attrs: Dict[str, str] = {}
                if "d.c." in lower:
                    sound_attrs["dacapo"] = "yes"
                elif "d.s." in lower:
                    sound_attrs["dalsegno"] = "segno"
                elif "to coda" in lower:
                    sound_attrs["tocoda"] = "coda"
                elif "fine" in lower or action == "stop":
                    sound_attrs["fine"] = "yes"
                if sound_attrs:
                    etree.SubElement(matched_dir, "sound", sound_attrs)


def _insert_dir_before_notes(meas_el: etree._Element, el: etree._Element) -> None:
    insert_idx = len(meas_el)
    for idx, child in enumerate(meas_el):
        if child.tag in {"note", "backup", "forward"} or (
            child.tag == "barline" and child.get("location") == "right"
        ):
            insert_idx = idx
            break
    meas_el.insert(insert_idx, el)


def _decode_chord_suffix_text(doc: EnigmaDocument, suffix_id: int) -> str:
    elements: List[Tuple[int, Record]] = []
    for rec in doc.others.all_with("chordSuffix", suffix_id):
        if not _is_score_record(rec):
            continue
        inci = field_int(rec.attrs.get("inci")) or 0
        elements.append((inci, rec))
    elements.sort(key=lambda item: item[0])
    chars: List[str] = []
    for _inci, rec in elements:
        sym = field_int(rec.fields.get("suffix"))
        if sym is None:
            continue
        if _record_flag(rec, "isNumber"):
            chars.append(str(sym))
        elif 32 <= sym <= 126:
            chars.append(chr(sym))
        elif sym == 176:
            chars.append("°")
        elif sym == 216:
            chars.append("ø")
    return "".join(chars)


def _infer_chord_kind(doc: EnigmaDocument, suffix_id: int, suffix_text: str) -> str:
    if suffix_id > 0:
        for rec in doc.others.all_with("chordSuffixPlay", suffix_id):
            if not _is_score_record(rec):
                continue
            vals = [
                v for k, raw in rec.fields.items()
                for v in [field_int(raw)]
                if v is not None and v > 0
            ]
            # Normalize semitone intervals to sorted unique nonzero mod-12 set where appropriate
            # Wait: 9th/11th/13th chords store intervals >12 (14=2, 17=5, 21=9)
            normalized = tuple(sorted({v % 12 for v in vals if v % 12 != 0}))
            if normalized in _CHORD_INTERVAL_KINDS:
                return _CHORD_INTERVAL_KINDS[normalized]

    t = suffix_text.strip()
    if not t:
        return "major"
    lower = t.lower()
    if lower in {"m", "min", "-"}:
        return "minor"
    if lower == "7":
        return "dominant"
    if lower in {"maj7", "m7+", "ma7", "Δ7", "Δ"}:
        return "major-seventh"
    if lower in {"m7", "min7", "-7"}:
        return "minor-seventh"
    if lower in {"dim", "°"}:
        return "diminished"
    if lower in {"dim7", "°7"}:
        return "diminished-seventh"
    if lower in {"m7b5", "ø", "ø7"}:
        return "half-diminished"
    if lower in {"aug", "+"}:
        return "augmented"
    if lower == "sus4":
        return "suspended-fourth"
    if lower == "sus2":
        return "suspended-second"
    if lower == "6":
        return "major-sixth"
    if lower in {"m6", "min6"}:
        return "minor-sixth"
    if lower == "9":
        return "dominant-ninth"
    if lower == "5":
        return "power"
    return "other"


def apply_chord_symbols(
    root: etree._Element,
    doc: EnigmaDocument,
    merged_staff_map: Dict[int, Tuple[str, int]],
) -> None:
    chords = [r for r in doc.details.of_tag("chordAssign") if _is_score_record(r)]
    if not chords:
        return

    keys = effective_keys(doc)
    transpositions = {
        field_int(r.attrs.get("cmper")): read_transposition(r)
        for r in doc.others.of_tag("staffSpec")
        if _is_score_record(r) and field_int(r.attrs.get("cmper")) is not None
    }

    part_map = {p.attrib["id"]: p for p in root.findall("part")}
    measure_map: Dict[Tuple[str, int], etree._Element] = {}
    divisions_by_part: Dict[str, int] = {}
    for pid, part in part_map.items():
        divs = field_int(part.findtext("measure/attributes/divisions")) or 1
        divisions_by_part[pid] = divs
        for meas in part.findall("measure"):
            m_num = field_int(meas.attrib.get("number"))
            if m_num is not None:
                measure_map[(pid, m_num)] = meas

    # Scale divisions if any chord horzEdu needs finer resolution
    edus_by_part: Dict[str, List[int]] = defaultdict(list)
    parsed_chords = []
    for rec in chords:
        staff = field_int(rec.attrs.get("cmper1"))
        meas_num = field_int(rec.attrs.get("cmper2"))
        if staff is None or meas_num is None:
            continue
        if staff in merged_staff_map:
            pid, local_staff = merged_staff_map[staff]
        else:
            pid, local_staff = f"P{staff}", 0
        if (pid, meas_num) not in measure_map:
            continue
        horz_edu = max(0, field_int(rec.fields.get("horzEdu")) or 0)
        if horz_edu > 0:
            edus_by_part[pid].append(horz_edu)
        parsed_chords.append((rec, staff, meas_num, pid, local_staff, horz_edu))

    for pid, edus in edus_by_part.items():
        part = part_map.get(pid)
        if part is None:
            continue
        div_el = part.find("measure/attributes/divisions")
        if div_el is None or not div_el.text:
            continue
        current = int(div_el.text)
        target = current
        for edu in edus:
            denom = Fraction(edu, _EDU_PER_QUARTER).denominator
            cand = math.lcm(target, denom)
            if cand <= 100_000:
                target = cand
        if target > current:
            factor = target // current
            div_el.text = str(target)
            for d_el in part.findall(".//duration"):
                if d_el.text:
                    d_el.text = str(int(d_el.text) * factor)
            for o_el in part.findall(".//offset"):
                if o_el.text:
                    o_el.text = str(int(o_el.text) * factor)
            divisions_by_part[pid] = target

    for rec, staff, meas_num, pid, local_staff, horz_edu in parsed_chords:
        if "showRoot" not in rec.fields and "rootScaleNum" not in rec.fields:
            continue
        root_scale = field_int(rec.fields.get("rootScaleNum")) or 0
        root_alt = field_int(rec.fields.get("rootAlter")) or 0
        key = decode_key(keys.get(meas_num, 0))
        trans = transpositions.get(staff, StaffTransposition(0, 0))
        spelled_root = spell_note(Note(root_scale, root_alt, False, False), key, trans).written

        suffix_id = field_int(rec.fields.get("suffix")) or 0
        show_suffix = _record_flag(rec, "showSuffix") or suffix_id > 0
        suffix_text = _decode_chord_suffix_text(doc, suffix_id) if show_suffix else ""
        kind_val = _infer_chord_kind(doc, suffix_id if show_suffix else 0, suffix_text)

        harmony = etree.Element("harmony")
        root_el = etree.SubElement(harmony, "root")
        etree.SubElement(root_el, "root-step").text = spelled_root.letter
        if spelled_root.alteration:
            etree.SubElement(root_el, "root-alter").text = str(spelled_root.alteration)

        kind_attrs = {"text": suffix_text} if suffix_text else {}
        etree.SubElement(harmony, "kind", kind_attrs).text = kind_val

        if _record_flag(rec, "showAltBass") or "bassScaleNum" in rec.fields:
            b_scale = field_int(rec.fields.get("bassScaleNum"))
            if b_scale is not None:
                b_alt = field_int(rec.fields.get("bassAlter")) or 0
                spelled_bass = spell_note(Note(b_scale, b_alt, False, False), key, trans).written
                bass_el = etree.SubElement(harmony, "bass")
                etree.SubElement(bass_el, "bass-step").text = spelled_bass.letter
                if spelled_bass.alteration:
                    etree.SubElement(bass_el, "bass-alter").text = str(spelled_bass.alteration)

        if horz_edu > 0:
            divs = divisions_by_part.get(pid, 1)
            off = int(round(horz_edu * divs / _EDU_PER_QUARTER))
            if off > 0:
                etree.SubElement(harmony, "offset").text = str(off)
        if local_staff > 0:
            etree.SubElement(harmony, "staff").text = str(local_staff)

        _insert_dir_before_notes(measure_map[(pid, meas_num)], harmony)


def _composite_pairs(
    doc: EnigmaDocument,
    upper_id: Optional[int],
    lower_id: Optional[int],
    is_alt_num: bool,
    is_alt_den: bool,
) -> Optional[List[Tuple[str, int, int]]]:
    if not is_alt_num and not is_alt_den:
        return None

    upper_groups: List[List[int]] = []
    if is_alt_num and upper_id is not None:
        up_rec = doc.others.get("timeUpper", upper_id)
        if up_rec is None:
            return None
        raw = up_rec.fields.get("tudata")
        items = raw if isinstance(raw, tuple) else (raw,) if isinstance(raw, Record) else ()
        for item in items:
            if not isinstance(item, Record):
                continue
            val = field_int(item.fields.get("integer"))
            if val is None or val <= 0:
                continue
            if "startGroup" in item.fields or not upper_groups:
                upper_groups.append([])
            upper_groups[-1].append(val)
    elif upper_id is not None and upper_id > 0:
        upper_groups = [[upper_id]]

    lower_groups: List[List[int]] = []
    if is_alt_den and lower_id is not None:
        lo_rec = doc.others.get("timeLower", lower_id)
        if lo_rec is None:
            return None
        raw = lo_rec.fields.get("tldata")
        items = raw if isinstance(raw, tuple) else (raw,) if isinstance(raw, Record) else ()
        for item in items:
            if not isinstance(item, Record):
                continue
            val = field_int(item.fields.get("integer"))
            if val is None or val <= 0:
                continue
            if "startGroup" in item.fields or not lower_groups:
                lower_groups.append([])
            lower_groups[-1].append(val)
    elif lower_id is not None and lower_id > 0:
        lower_groups = [[lower_id]]

    if not upper_groups or not lower_groups:
        return None

    pairs: List[Tuple[str, int, int]] = []
    count = min(len(upper_groups), len(lower_groups))
    for i in range(count):
        u_vals = upper_groups[i]
        unit_edu = lower_groups[i][0]
        if unit_edu <= 0 or 4096 % unit_edu != 0:
            return None
        beat_type = 4096 // unit_edu
        beats_expr = "+".join(str(v) for v in u_vals)
        total_edu = sum(u_vals) * unit_edu
        pairs.append((beats_expr, beat_type, total_edu))
    return pairs or None


def _edu_to_simple_time(total_edu: int) -> Tuple[int, int]:
    for unit in (1024, 512, 256, 128, 64, 32):
        if total_edu % unit == 0:
            return total_edu // unit, unit
    return 4, 1024


@dataclass(frozen=True)
class KeyWrapOverride:
    staff: int
    measure: int
    interval: int
    raw_written_fifths: int
    wrapped_written_fifths: int


def prepare_export_safety(
    doc: EnigmaDocument,
) -> Tuple[EnigmaDocument, Dict[int, List[Tuple[str, int]]], Dict[int, List[KeyWrapOverride]]]:
    composite_timesigs: Dict[int, List[Tuple[str, int]]] = {}
    new_others: List[Record] = []
    others_changed = False

    for rec in doc.others.records:
        if rec.tag == "measSpec" and _is_score_record(rec):
            meas_num = field_int(rec.attrs.get("cmper"))
            alt_num = _record_flag(rec, "altNumTsig")
            alt_den = _record_flag(rec, "altDenTsig")
            if meas_num is not None and (alt_num or alt_den):
                b_raw = field_int(rec.fields.get("beats"))
                d_raw = field_int(rec.fields.get("divbeat"))
                pairs = _composite_pairs(doc, b_raw, d_raw, alt_num, alt_den)
                if pairs:
                    total_edu = sum(p[2] for p in pairs)
                    safe_beats, safe_divbeat = _edu_to_simple_time(total_edu)
                    fields = dict(rec.fields)
                    fields["beats"] = str(safe_beats)
                    fields["divbeat"] = str(safe_divbeat)
                    rec = replace(rec, fields=fields)
                    others_changed = True
                    composite_timesigs[meas_num] = [(p[0], p[1]) for p in pairs]
        new_others.append(rec)

    # Check for +-7 key wrap overflow on transposing staves
    keys = effective_keys(doc)
    key_wrap_by_staff: Dict[int, List[KeyWrapOverride]] = defaultdict(list)
    overflow_staves: set[int] = set()
    for rec in new_others:
        if rec.tag != "staffSpec" or not _is_score_record(rec):
            continue
        staff = field_int(rec.attrs.get("cmper"))
        if staff is None:
            continue
        trans = read_transposition(rec)
        if trans.adjust == 0:
            continue
        t_rec = rec.fields.get("transposition")
        no_key_opt = isinstance(t_rec, Record) and "noKeyOpt" in t_rec.fields
        for meas_num, raw_key in keys.items():
            concert = decode_key(raw_key)
            raw_written = concert.fifths + trans.adjust
            if not (-7 <= raw_written <= 7) and not no_key_opt:
                overflow_staves.add(staff)
                wrapped = raw_written - 12 if raw_written > 7 else raw_written + 12
                key_wrap_by_staff[staff].append(
                    KeyWrapOverride(
                        staff=staff,
                        measure=meas_num,
                        interval=trans.interval,
                        raw_written_fifths=raw_written,
                        wrapped_written_fifths=wrapped,
                    )
                )

    if overflow_staves:
        adjusted_others: List[Record] = []
        for rec in new_others:
            if rec.tag == "staffSpec" and _is_score_record(rec):
                staff = field_int(rec.attrs.get("cmper"))
                if staff in overflow_staves:
                    t_rec = rec.fields.get("transposition")
                    if isinstance(t_rec, Record):
                        ks = t_rec.fields.get("keysig")
                        if isinstance(ks, Record):
                            ks_fields = dict(ks.fields)
                            ks_fields["adjust"] = "0"
                            t_fields = dict(t_rec.fields)
                            t_fields["keysig"] = replace(ks, fields=ks_fields)
                            s_fields = dict(rec.fields)
                            s_fields["transposition"] = replace(t_rec, fields=t_fields)
                            rec = replace(rec, fields=s_fields)
                            others_changed = True
            adjusted_others.append(rec)
        new_others = adjusted_others

    if not others_changed:
        return doc, composite_timesigs, dict(key_wrap_by_staff)
    safe_doc = EnigmaDocument(
        version=doc.version,
        header=doc.header,
        mappings=doc.mappings,
        options=doc.options,
        others=OthersPool(tuple(new_others)),
        details=doc.details,
        entries=doc.entries,
        texts=doc.texts,
    )
    return safe_doc, composite_timesigs, dict(key_wrap_by_staff)


_MAJOR_PERFECT_SEMI = (0, 2, 4, 5, 7, 9, 11)
_DIATONIC_LETTERS = "CDEFGAB"
_LETTER_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_SHARP_ORDER = "FCGDAEB"
_FLAT_ORDER = "BEADGCF"


def _chromatic_semitones(diatonic: int, alteration: int) -> int:
    if diatonic >= 0:
        return (diatonic // 7) * 12 + _MAJOR_PERFECT_SEMI[diatonic % 7] + alteration
    d = abs(diatonic)
    return -((d // 7) * 12 + _MAJOR_PERFECT_SEMI[d % 7]) + alteration


def _shift_pitch_element(pitch_el: etree._Element, diatonic: int, semitones: int) -> None:
    step = pitch_el.findtext("step")
    oct_str = pitch_el.findtext("octave")
    if step not in _LETTER_SEMITONES or oct_str is None:
        return
    octave = int(oct_str)
    alter = field_int(pitch_el.findtext("alter")) or 0
    midi = (octave + 1) * 12 + _LETTER_SEMITONES[step] + alter + semitones
    dpos = octave * 7 + _DIATONIC_LETTERS.index(step) + diatonic
    new_oct, new_idx = divmod(dpos, 7)
    new_step = _DIATONIC_LETTERS[new_idx]
    new_alt = midi - ((new_oct + 1) * 12 + _LETTER_SEMITONES[new_step])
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
    parent = pitch_el.getparent()
    if parent is not None:
        acc_el = parent.find("accidental")
        if acc_el is not None and new_alt in _ALTER_TO_ACCIDENTAL:
            acc_el.text = _ALTER_TO_ACCIDENTAL[new_alt]


def _append_transpose_elem(attrs: etree._Element, total_diatonic: int, total_chromatic: int) -> None:
    if attrs.find("transpose") is not None:
        return
    sign = 1 if total_diatonic >= 0 else -1
    octaves = sign * (abs(total_diatonic) // 7)
    tr = etree.SubElement(attrs, "transpose")
    etree.SubElement(tr, "diatonic").text = str(total_diatonic - 7 * octaves)
    etree.SubElement(tr, "chromatic").text = str(total_chromatic - 12 * octaves)
    if octaves:
        etree.SubElement(tr, "octave-change").text = str(octaves)


def apply_chromatic_transpositions(root: etree._Element, doc: EnigmaDocument) -> None:
    chrom_by_part: Dict[str, Tuple[int, int]] = {}
    for rec in doc.others.of_tag("staffSpec"):
        if not _is_score_record(rec):
            continue
        staff = field_int(rec.attrs.get("cmper"))
        if staff is None:
            continue
        tr = rec.fields.get("transposition")
        if not isinstance(tr, Record):
            continue
        chrom = tr.fields.get("chromatic")
        if isinstance(chrom, Record):
            diat = field_int(chrom.fields.get("diatonic")) or 0
            alt = field_int(chrom.fields.get("alteration")) or 0
            if diat != 0 or alt != 0:
                chrom_by_part[f"P{staff}"] = (diat, _chromatic_semitones(diat, alt))

    if not chrom_by_part:
        return

    for part in root.findall("part"):
        pid = part.attrib.get("id", "")
        if pid not in chrom_by_part:
            continue
        diat, semi = chrom_by_part[pid]
        for idx, meas in enumerate(part.findall("measure")):
            if idx == 0:
                attrs = meas.find("attributes")
                if attrs is not None:
                    _append_transpose_elem(attrs, -diat, -semi)
            for note_el in meas.findall("note"):
                pitch_el = note_el.find("pitch")
                if pitch_el is not None:
                    _shift_pitch_element(pitch_el, diat, semi)


def apply_key_wrap_overrides(
    root: etree._Element,
    doc: EnigmaDocument,
    key_wrap_by_staff: Dict[int, List[KeyWrapOverride]],
) -> None:
    if not key_wrap_by_staff:
        return
    trans_by_staff = {
        field_int(r.attrs.get("cmper")): read_transposition(r)
        for r in doc.others.of_tag("staffSpec")
        if _is_score_record(r) and field_int(r.attrs.get("cmper")) is not None
    }
    for staff, overrides in key_wrap_by_staff.items():
        part = root.find(f"part[@id='P{staff}']")
        if part is None:
            continue
        trans = trans_by_staff.get(staff)
        if trans is None:
            continue
        by_meas = {ov.measure: ov for ov in overrides}
        # Note: export_doc set keysig.adjust=0 for this entire staff, so shift ALL measures cleanly
        # Measures in by_meas wrap +-12 fifths (+-1 diatonic enharmonic step with 0 semitones)
        semi = (7 * trans.adjust) % 12 + 12 * (trans.interval // 7)
        for idx, meas in enumerate(part.findall("measure")):
            m_num = field_int(meas.attrib.get("number"))
            if m_num is None:
                continue
            ov = by_meas.get(m_num)
            kf = meas.find("attributes/key/fifths")
            if kf is not None and kf.text is not None:
                c_fifths = int(kf.text)
                if ov is not None:
                    kf.text = str(ov.wrapped_written_fifths)
                else:
                    kf.text = str(c_fifths + trans.adjust)
            if idx == 0:
                attrs = meas.find("attributes")
                if attrs is not None:
                    for old in attrs.findall("transpose"):
                        attrs.remove(old)
                    _append_transpose_elem(attrs, -trans.interval, -semi)

            # Transpose concert notes to written (and enharmonically shift +-12 fifths if wrapped)
            enh_step = 0
            if ov is not None:
                enh_step = -7 if ov.raw_written_fifths > 7 else 7
                # Shifting fifths by -12 (e.g. G# -> Ab, +8 -> -4): diatonic letter shifts UP 1 step (G->A, +1) or DOWN?
                # C# (+7) vs Db (-5): C -> D (+1 step) for -12 fifths; Cb (-7) vs B (+5): C -> B (-1 step) for +12 fifths!
                enh_step = 1 if ov.raw_written_fifths > 7 else -1
            for note_el in meas.findall("note"):
                pitch_el = note_el.find("pitch")
                if pitch_el is not None:
                    _shift_pitch_element(pitch_el, trans.interval + enh_step, semi)


def apply_time_signatures_and_barlines(
    root: etree._Element,
    doc: EnigmaDocument,
    composite_timesigs: Dict[int, List[Tuple[str, int]]],
) -> None:
    meas_specs = {
        field_int(r.attrs.get("cmper")): r
        for r in doc.others.of_tag("measSpec")
        if _is_score_record(r) and field_int(r.attrs.get("cmper")) is not None
    }
    barline_map = {
        "dash": "dashed",
        "partial": "tick",
        "solid": "heavy",
        "none": "none",
    }

    for part in root.findall("part"):
        prev_displayed: Optional[Tuple[Tuple[Tuple[str, int], ...], bool]] = None
        for meas in part.findall("measure"):
            m_num = field_int(meas.attrib.get("number"))
            if m_num is None or m_num not in meas_specs:
                continue
            spec = meas_specs[m_num]

            # Barlines (dashed / tick / heavy / none)
            bl_type = spec.fields.get("barline")
            if isinstance(bl_type, str) and bl_type in barline_map:
                if meas.find("barline[@location='right']") is None:
                    bl = etree.SubElement(meas, "barline", {"location": "right"})
                    etree.SubElement(bl, "bar-style").text = barline_map[bl_type]

            # Time signature: display override, composite, or abbreviated symbol
            attrs = meas.find("attributes")
            time_el = attrs.find("time") if attrs is not None else None
            use_disp = _record_flag(spec, "useDisplayTimesig")
            disp_alt_num = _record_flag(spec, "displayAltNumTsig")
            disp_alt_den = _record_flag(spec, "displayAltDenTsig")
            abbrv = _record_flag(spec, "abbrvTime")

            pairs: Optional[List[Tuple[str, int]]] = None
            if use_disp:
                if disp_alt_num or disp_alt_den:
                    d_pairs = _composite_pairs(
                        doc,
                        field_int(spec.fields.get("dispBeats")),
                        field_int(spec.fields.get("dispDivbeat")),
                        disp_alt_num,
                        disp_alt_den,
                    )
                    if d_pairs:
                        pairs = [(p[0], p[1]) for p in d_pairs]
                else:
                    try:
                        db = field_int(spec.fields.get("dispBeats"))
                        dd = field_int(spec.fields.get("dispDivbeat"))
                        if db and dd:
                            ts = EnigmaTimeSignature(beats=db, division_edu=dd)
                            pairs = [(str(ts.numerator), ts.denominator)]
                    except Exception:
                        pairs = None
            elif m_num in composite_timesigs:
                pairs = composite_timesigs[m_num]
            else:
                try:
                    ts = read_time_signature(spec)
                    actual_pairs = [(str(ts.numerator), ts.denominator)]
                    if prev_displayed is not None and (tuple(actual_pairs), abbrv) != prev_displayed:
                        pairs = actual_pairs
                except Exception:
                    pass

            if pairs is not None:
                if attrs is None:
                    attrs = etree.Element("attributes")
                    insert_at = 1 if (len(meas) and meas[0].tag == "barline" and meas[0].get("location") == "left") else 0
                    meas.insert(insert_at, attrs)
                if time_el is None:
                    time_el = etree.Element("time")
                    insert_at = len(attrs)
                    for idx, child in enumerate(attrs):
                        if child.tag not in {"divisions", "key"}:
                            insert_at = idx
                            break
                    attrs.insert(insert_at, time_el)
                else:
                    time_el.clear()
                for b_str, bt in pairs:
                    etree.SubElement(time_el, "beats").text = b_str
                    etree.SubElement(time_el, "beat-type").text = str(bt)

            if time_el is not None:
                if abbrv:
                    b_txt = time_el.findtext("beats")
                    bt_txt = time_el.findtext("beat-type")
                    if b_txt == "4" and bt_txt == "4":
                        time_el.set("symbol", "common")
                    elif b_txt == "2" and bt_txt == "2":
                        time_el.set("symbol", "cut")
                cur_pairs = tuple(
                    (b.text or "", int(bt.text))
                    for b, bt in zip(time_el.findall("beats"), time_el.findall("beat-type"))
                    if bt.text is not None
                )
                prev_displayed = (cur_pairs, abbrv)


def apply_mid_measure_clefs(root: etree._Element, doc: EnigmaDocument) -> None:
    clef_table = clef_definitions(doc)
    signs = {
        ClefSign.G: ("G", 2, None),
        ClefSign.F: ("F", 4, None),
        ClefSign.C: ("C", 3, None),
        ClefSign.SHAPE: ("percussion", None, None),
    }
    octave_chars = {86: ("G", 2, -1), 160: ("G", 2, 1), 230: ("F", 4, -1)}

    def _clef_elem(clef_idx: int) -> Optional[etree._Element]:
        cdef = clef_table.get(clef_idx)
        if cdef is None:
            return None
        if not cdef.is_shape and cdef.clef_char in octave_chars:
            s, l, oct_c = octave_chars[cdef.clef_char]
        elif cdef.sign in signs:
            s, l, oct_c = signs[cdef.sign]
        else:
            return None
        el = etree.Element("clef")
        etree.SubElement(el, "sign").text = s
        if l is not None:
            etree.SubElement(el, "line").text = str(l)
        if oct_c is not None:
            etree.SubElement(el, "clef-octave-change").text = str(oct_c)
        return el

    for gf in doc.details.of_tag("gfhold"):
        if not _is_score_record(gf) or "clefListID" not in gf.fields:
            continue
        staff = field_int(gf.attrs.get("cmper1"))
        meas_num = field_int(gf.attrs.get("cmper2"))
        clist_id = field_int(gf.fields.get("clefListID"))
        if staff is None or meas_num is None or clist_id is None:
            continue
        part = root.find(f"part[@id='P{staff}']")
        if part is None:
            continue
        meas = part.find(f"measure[@number='{meas_num}']")
        if meas is None:
            continue
        divs = field_int(part.findtext("measure/attributes/divisions")) or 1

        items: List[Tuple[int, int]] = []
        for cl_rec in doc.others.all_with("clefList", clist_id):
            if not _is_score_record(cl_rec):
                continue
            c_idx = field_int(cl_rec.fields.get("clef"))
            x_edu = field_int(cl_rec.fields.get("xEduPos")) or 0
            if c_idx is not None:
                items.append((x_edu, c_idx))
        items.sort(key=lambda pair: pair[0])
        if not items:
            continue

        # Map notes in first voice to their start division
        note_starts: List[Tuple[int, etree._Element]] = []
        cursor = 0
        first_voice: Optional[str] = None
        for child in meas:
            if child.tag != "note" or child.find("chord") is not None:
                continue
            v = child.findtext("voice") or "1"
            if first_voice is None:
                first_voice = v
            if v != first_voice:
                continue
            note_starts.append((cursor, child))
            cursor += field_int(child.findtext("duration")) or 0

        for x_edu, c_idx in items:
            if x_edu <= 0:
                continue
            target_div = int(round(x_edu * divs / _EDU_PER_QUARTER))
            target_note = min(note_starts, key=lambda pair: abs(pair[0] - target_div))[1] if note_starts else None
            c_el = _clef_elem(c_idx)
            if c_el is not None and target_note is not None:
                attr_el = etree.Element("attributes")
                attr_el.append(c_el)
                meas.insert(list(meas).index(target_note), attr_el)


def apply_chorus_section_lyrics(
    doc: EnigmaDocument,
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
) -> None:
    by_entry = lyrics_by_entry(doc)
    if not by_entry:
        return
    all_tracks = sorted(
        {(lyr.kind, lyr.number) for lyr_list in by_entry.values() for lyr in lyr_list},
        key=lambda item: ({LyricKind.VERSE: 0, LyricKind.CHORUS: 1, LyricKind.SECTION: 2}[item[0]], item[1]),
    )
    if not any(kind != LyricKind.VERSE for kind, _ in all_tracks):
        return
    track_num = {key: idx for idx, key in enumerate(all_tracks, start=1)}
    locs = locate_entries(doc)
    for entnum, lyr_list in by_entry.items():
        for loc in locs.get(entnum, ()):
            found = note_by_part_entry.get((f"P{loc.staff}", entnum))
            if found is None:
                continue
            note_el = found[1]
            sorted_lyrs = sorted(lyr_list, key=lambda item: ({LyricKind.VERSE: 0, LyricKind.CHORUS: 1, LyricKind.SECTION: 2}[item.kind], item.number))
            for lyr_el, lyr_obj in zip(note_el.findall("lyric"), sorted_lyrs):
                lyr_el.set("number", str(track_num[(lyr_obj.kind, lyr_obj.number)]))
                if lyr_obj.kind != LyricKind.VERSE:
                    lyr_el.set("name", f"{lyr_obj.kind.value.title()} {lyr_obj.number}")


def apply_repeat_ending_texts(root: etree._Element, doc: EnigmaDocument) -> None:
    custom: Dict[int, str] = {}
    for rec in doc.others.of_tag("repeatEndingText"):
        if not _is_score_record(rec):
            continue
        meas = field_int(rec.attrs.get("cmper"))
        txt = rec.fields.get("rptText")
        if meas is not None and isinstance(txt, str):
            cleaned = plain_text(txt).strip()
            if cleaned:
                custom[meas] = cleaned
    if not custom:
        return
    for meas in root.findall(".//measure"):
        m_num = field_int(meas.attrib.get("number"))
        if m_num is None or m_num not in custom:
            continue
        for ending in meas.findall("barline/ending"):
            if ending.get("number") == "":
                ending.set("number", "1")
            if ending.get("type") == "start":
                ending.text = custom[m_num]

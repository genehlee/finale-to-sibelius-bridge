import argparse
import json
import re
import sys
import zipfile
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import quoteattr

from finale_file_parser.container.models import CorruptContainerError
from finale_file_parser.enigma.document import (
    DetailsPool,
    EnigmaDocument,
    EntriesPool,
    MalformedEnigmaError,
    OthersPool,
    Record,
    field_int,
)
from finale_file_parser.enigma.groups import staff_order
from finale_file_parser.enigma.key import UnsupportedKeyError, decode_key
from finale_file_parser.enigma.location import EntryLocation, MalformedScoreError, locate_entries
from finale_file_parser.enigma.models import CorruptScoreError
from finale_file_parser.enigma.text import plain_text
from finale_file_parser.enigma.to_ir import RESERVED_STAFF, build_score
from finale_file_parser.enigma.tuplet import entry_chain, sounded_durations, tuplets_by_entry
from finale_file_parser.errors import FinaleFileError, NotFinaleFileError
from finale_file_parser.export.musicxml import ExportError, to_musicxml
from finale_file_parser.formats.dynamics import DYNAMICS_CATEGORY, described_dynamic, dynamic_for
from finale_file_parser.reader import read_document

from schemas.patch_schema import (
    EDU_PER_QUARTER,
    EFIX_PER_EVPU,
    EVPU16THS_PER_EVPU,
    EVPU_PER_SPACE,
    STANDARD_STAFF_SPACES,
    BreakType,
    MeasureBreakPatch,
    ObjectCategory,
    ObjectOverridePatch,
    PageGeometry,
    PatchManifest,
    PresetMode,
    evpu_to_mm,
    evpu_to_spaces,
)

MXL_MIMETYPE = b"application/vnd.recordare.musicxml"
MXL_MEDIA_TYPE = "application/vnd.recordare.musicxml+xml"
_REHEARSAL_RE = re.compile(r"\^rehearsal\(\)")
_MUSIC_FONT_RE = re.compile(r"\^fontMus\(")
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
_HAIRPIN_TYPES = frozenset({"cresc", "decresc"})
_LYRIC_SHAPE_TYPES = frozenset({"hyphen", "wordExt"})


@dataclass(frozen=True)
class _ExprTextInfo:
    printed: str
    in_music_font: bool
    is_rehearsal: bool


def _is_score_record(record: Record) -> bool:
    return "part" not in record.attrs


def _record_flag(record: Record, name: str) -> bool:
    return name in record.fields


def _record_int(record: Record, name: str, default: int = 0) -> int:
    value = field_int(record.fields.get(name))
    return default if value is None else value


def _record_str(record: Record, name: str, default: str = "") -> str:
    value = record.fields.get(name)
    return value if isinstance(value, str) else default


def _nested_record(record: Record, name: str) -> Optional[Record]:
    value = record.fields.get(name)
    return value if isinstance(value, Record) else None


def _write_compressed_mxl(musicxml_bytes: bytes, mxl_path: Path) -> None:
    rootfile_name = f"{mxl_path.stem}.musicxml"
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<container>\n"
        "  <rootfiles>\n"
        f'    <rootfile full-path={quoteattr(rootfile_name)} media-type="{MXL_MEDIA_TYPE}"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode("utf-8")

    with zipfile.ZipFile(mxl_path, "w") as zf:
        mimetype_info = zipfile.ZipInfo("mimetype")
        mimetype_info.compress_type = zipfile.ZIP_STORED
        mimetype_info.extra = b""
        zf.writestr(mimetype_info, MXL_MIMETYPE)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr(rootfile_name, musicxml_bytes, compress_type=zipfile.ZIP_DEFLATED)


def _score_staff_index_map(doc: EnigmaDocument, locations: Dict[int, Tuple[EntryLocation, ...]]) -> Dict[int, int]:
    present = {
        loc.staff
        for places in locations.values()
        for loc in places
        if loc.staff != RESERVED_STAFF
    }
    ordered = [s for s in staff_order(doc) if s != RESERVED_STAFF]
    staves = [s for s in ordered if s in present] + sorted(present - set(ordered))
    if not staves:
        staves = ordered
    return {staff_id: idx for idx, staff_id in enumerate(staves, start=1)}


def _extract_systems_and_pages(
    doc: EnigmaDocument,
) -> Tuple[Dict[int, Record], Dict[int, Record], Dict[int, int]]:
    systems: Dict[int, Record] = {}
    for rec in doc.others.of_tag("staffSystemSpec"):
        if not _is_score_record(rec):
            continue
        sys_id = field_int(rec.attrs.get("cmper"))
        if sys_id is not None and sys_id > 0:
            systems[sys_id] = rec

    pages: Dict[int, Record] = {}
    for rec in doc.others.of_tag("pageSpec"):
        if not _is_score_record(rec):
            continue
        page_id = field_int(rec.attrs.get("cmper"))
        if page_id is not None and page_id > 0:
            pages[page_id] = rec

    system_to_page: Dict[int, int] = {}
    sorted_page_ids = sorted(pages)
    for idx, page_id in enumerate(sorted_page_ids):
        first_sys = _record_int(pages[page_id], "firstSystem", 0)
        if first_sys <= 0:
            continue
        next_first_sys: Optional[int] = None
        for next_page_id in sorted_page_ids[idx + 1 :]:
            candidate = _record_int(pages[next_page_id], "firstSystem", 0)
            if candidate > 0:
                next_first_sys = candidate
                break
        for sys_id in sorted(systems):
            if sys_id >= first_sys and (next_first_sys is None or sys_id < next_first_sys):
                system_to_page[sys_id] = page_id

    return systems, pages, system_to_page


def _build_measure_system_map(systems: Dict[int, Record]) -> Dict[int, int]:
    meas_to_sys: Dict[int, int] = {}
    for sys_id, rec in sorted(systems.items()):
        start_meas = _record_int(rec, "startMeas", 0)
        end_meas = _record_int(rec, "endMeas", 0)
        if start_meas > 0 and end_meas > start_meas:
            for meas in range(start_meas, end_meas):
                meas_to_sys[meas] = sys_id
    return meas_to_sys


def _staff_scale_pct(
    doc: EnigmaDocument,
    systems: Dict[int, Record],
    pages: Dict[int, Record],
    system_to_page: Dict[int, int],
    meas_to_sys: Dict[int, int],
    measure: int,
    staff_id: int,
) -> float:
    sys_id = meas_to_sys.get(measure)
    if sys_id is None:
        return 100.0
    sys_rec = systems.get(sys_id)
    if sys_rec is None:
        return 100.0

    page_pct = 100.0
    page_id = system_to_page.get(sys_id)
    if page_id is not None and page_id in pages:
        raw_page_pct = _record_int(pages[page_id], "percent", 100)
        if raw_page_pct > 0:
            page_pct = float(raw_page_pct)

    sys_pct = float(_record_int(sys_rec, "ssysPercent", 100) or 100)
    staff_height_efix = _record_int(sys_rec, "staffHeight", 0)
    height_ratio = (
        (staff_height_efix / EFIX_PER_EVPU) / (STANDARD_STAFF_SPACES * EVPU_PER_SPACE)
        if staff_height_efix > 0
        else 1.0
    )

    staff_pct = 100.0
    if _record_flag(sys_rec, "hasStaffScaling"):
        size_rec = doc.details.get("staffSize", sys_id, staff_id)
        if size_rec is not None and _is_score_record(size_rec):
            raw_staff_pct = _record_int(size_rec, "staffPercent", 100)
            if raw_staff_pct > 0:
                staff_pct = float(raw_staff_pct)

    effective_pct = 100.0 * (page_pct / 100.0) * (sys_pct / 100.0) * height_ratio * (staff_pct / 100.0)
    return effective_pct if effective_pct > 0 else 100.0


def _extract_page_geometry(
    doc: EnigmaDocument,
    systems: Dict[int, Record],
    pages: Dict[int, Record],
    warnings: List[str],
) -> PageGeometry:
    defaults = PageGeometry()

    page_opts = doc.options.get("pageFormatOptions")
    score_fmt = _nested_record(page_opts, "pageFormatScore") if page_opts is not None else None

    first_page = next((pages[pid] for pid in sorted(pages) if _record_int(pages[pid], "firstSystem", 0) != -1), None)
    if first_page is None and pages:
        first_page = pages[min(pages)]
    first_sys = systems[min(systems)] if systems else None

    width_evpu = 0
    height_evpu = 0
    page_pct = 100
    marg_top = 0
    marg_bottom = 0
    marg_left = 0
    marg_right = 0
    has_margins = False

    if first_page is not None:
        width_evpu = _record_int(first_page, "width", 0)
        height_evpu = _record_int(first_page, "height", 0)
        page_pct = _record_int(first_page, "percent", 100) or 100
        if any(k in first_page.fields for k in ("margTop", "margBottom", "margLeft", "margRight")):
            marg_top = abs(_record_int(first_page, "margTop", 0))
            marg_bottom = abs(_record_int(first_page, "margBottom", 0))
            marg_left = abs(_record_int(first_page, "margLeft", 0))
            marg_right = abs(_record_int(first_page, "margRight", 0))
            has_margins = True

    if score_fmt is not None:
        if width_evpu <= 0:
            width_evpu = _record_int(score_fmt, "pageWidth", 0)
        if height_evpu <= 0:
            height_evpu = _record_int(score_fmt, "pageHeight", 0)
        if page_pct <= 0 or first_page is None:
            page_pct = _record_int(score_fmt, "pagePercent", 100) or 100
        if not has_margins:
            marg_top = abs(_record_int(score_fmt, "leftPageMarginTop", 0))
            marg_bottom = abs(_record_int(score_fmt, "leftPageMarginBottom", 0))
            marg_left = abs(_record_int(score_fmt, "leftPageMarginLeft", 0))
            marg_right = abs(_record_int(score_fmt, "leftPageMarginRight", 0))
            has_margins = any(
                k in score_fmt.fields
                for k in (
                    "leftPageMarginTop",
                    "leftPageMarginBottom",
                    "leftPageMarginLeft",
                    "leftPageMarginRight",
                )
            )

    staff_height_evpu = 0.0
    sys_pct = 100
    if first_sys is not None:
        raw_efix = _record_int(first_sys, "staffHeight", 0)
        if raw_efix > 0:
            staff_height_evpu = raw_efix / EFIX_PER_EVPU
        sys_pct = _record_int(first_sys, "ssysPercent", 100) or 100
    if staff_height_evpu <= 0.0 and score_fmt is not None:
        raw_16ths = _record_int(score_fmt, "rawStaffHeight", 0)
        if raw_16ths > 0:
            staff_height_evpu = raw_16ths / EVPU16THS_PER_EVPU
        sys_pct = _record_int(score_fmt, "sysPercent", 100) or 100

    if width_evpu <= 0 and height_evpu <= 0 and staff_height_evpu <= 0.0 and not has_margins:
        warnings.append("Page geometry records absent; using default A4/7mm PageGeometry.")
        return defaults

    combined_scale = (page_pct / 100.0) * (sys_pct / 100.0)
    if combined_scale <= 0:
        combined_scale = 1.0

    staff_size_mm = (
        evpu_to_mm(staff_height_evpu * combined_scale)
        if staff_height_evpu > 0.0
        else defaults.staff_size_mm
    )
    space_evpu = (
        (staff_height_evpu * combined_scale) / STANDARD_STAFF_SPACES
        if staff_height_evpu > 0.0
        else EVPU_PER_SPACE
    )
    margin_scale_pct = (space_evpu / EVPU_PER_SPACE) * 100.0 if space_evpu > 0 else 100.0

    return PageGeometry(
        page_width_mm=evpu_to_mm(width_evpu) if width_evpu > 0 else defaults.page_width_mm,
        page_height_mm=evpu_to_mm(height_evpu) if height_evpu > 0 else defaults.page_height_mm,
        staff_size_mm=staff_size_mm,
        top_margin_spaces=evpu_to_spaces(marg_top, margin_scale_pct) if has_margins else defaults.top_margin_spaces,
        bottom_margin_spaces=evpu_to_spaces(marg_bottom, margin_scale_pct) if has_margins else defaults.bottom_margin_spaces,
        left_margin_spaces=evpu_to_spaces(marg_left, margin_scale_pct) if has_margins else defaults.left_margin_spaces,
        right_margin_spaces=evpu_to_spaces(marg_right, margin_scale_pct) if has_margins else defaults.right_margin_spaces,
    )


def _extract_measure_breaks(
    doc: EnigmaDocument,
    systems: Dict[int, Record],
    pages: Dict[int, Record],
) -> List[MeasureBreakPatch]:
    break_by_measure: Dict[int, BreakType] = {}
    locked_measures: set[int] = set()

    for lock_rec in doc.others.of_tag("lockMeas"):
        if not _is_score_record(lock_rec):
            continue
        start_meas = field_int(lock_rec.attrs.get("cmper"))
        end_meas = _record_int(lock_rec, "endMeas", 0)
        if start_meas is not None and start_meas >= 1 and end_meas > start_meas:
            locked_measures.add(end_meas - 1)

    for meas_rec in doc.others.of_tag("measSpec"):
        if not _is_score_record(meas_rec):
            continue
        meas_num = field_int(meas_rec.attrs.get("cmper"))
        if meas_num is None or meas_num < 1:
            continue
        if _record_flag(meas_rec, "pageBreak"):
            if meas_num > 1:
                break_by_measure[meas_num - 1] = BreakType.PAGE
        elif _record_flag(meas_rec, "lineBreak"):
            if meas_num > 1 and break_by_measure.get(meas_num - 1) != BreakType.PAGE:
                break_by_measure[meas_num - 1] = BreakType.SYSTEM

    page_start_systems: set[int] = set()
    for page_id in sorted(pages):
        if page_id <= 1:
            continue
        first_sys = _record_int(pages[page_id], "firstSystem", 0)
        if first_sys > 0:
            page_start_systems.add(first_sys)

    sorted_sys_ids = sorted(systems)
    for sys_id in sorted_sys_ids:
        sys_rec = systems[sys_id]
        start_meas = _record_int(sys_rec, "startMeas", 0)
        end_meas = _record_int(sys_rec, "endMeas", 0)
        if start_meas <= 0 or end_meas <= start_meas:
            continue
        if sys_id in page_start_systems and start_meas > 1:
            break_by_measure[start_meas - 1] = BreakType.PAGE
        elif sys_id > sorted_sys_ids[0] and start_meas > 1:
            if break_by_measure.get(start_meas - 1) != BreakType.PAGE:
                break_by_measure[start_meas - 1] = BreakType.SYSTEM

    for locked_last_meas in locked_measures:
        if locked_last_meas >= 1 and locked_last_meas not in break_by_measure:
            break_by_measure[locked_last_meas] = BreakType.SYSTEM

    return [
        MeasureBreakPatch(
            measure_number=meas_num,
            break_type=break_by_measure[meas_num],
            lock_system=meas_num in locked_measures,
        )
        for meas_num in sorted(break_by_measure)
    ]


def _entry_beat_offsets(doc: EnigmaDocument) -> Dict[Tuple[int, int, int, int], float]:
    locations = locate_entries(doc)
    chain = entry_chain(doc)
    sounded = sounded_durations(chain, tuplets_by_entry(doc))

    by_cell_layer: Dict[Tuple[int, int, int], List[int]] = defaultdict(list)
    for entnum in chain.order:
        for loc in locations.get(entnum, ()):
            by_cell_layer[(loc.staff, loc.measure, loc.layer)].append(entnum)

    offsets: Dict[Tuple[int, int, int, int], float] = {}
    for (staff, measure, layer), entnums in by_cell_layer.items():
        elapsed_edu = 0.0
        for entnum in entnums:
            offsets[(entnum, staff, measure, layer)] = round(elapsed_edu / EDU_PER_QUARTER, 4)
            elapsed_edu += float(sounded[entnum])
    return offsets


def _expression_texts(doc: EnigmaDocument) -> Dict[int, _ExprTextInfo]:
    out: Dict[int, _ExprTextInfo] = {}
    for rec in doc.texts.records:
        if rec.tag != "expression" or not _is_score_record(rec):
            continue
        num = field_int(rec.attrs.get("number"))
        if num is None:
            continue
        markup = rec.text or ""
        out[num] = _ExprTextInfo(
            printed=plain_text(markup),
            in_music_font=bool(_MUSIC_FONT_RE.search(markup)),
            is_rehearsal=bool(_REHEARSAL_RE.search(markup)),
        )
    return out


def _rehearsal_labels(
    doc: EnigmaDocument,
    definitions: Dict[int, Record],
    texts: Dict[int, _ExprTextInfo],
) -> Dict[int, str]:
    styles: Dict[int, str] = {}
    for rec in doc.others.of_tag("measExprAssign"):
        if not _is_score_record(rec):
            continue
        measure = field_int(rec.attrs.get("cmper"))
        expr_id = field_int(rec.fields.get("textExprID"))
        if measure is None or expr_id is None or expr_id not in texts:
            continue
        if not texts[expr_id].is_rehearsal:
            continue
        defn = definitions.get(expr_id)
        style = _record_str(defn, "rehearsalMarkStyle") if defn is not None else ""
        if style in ("measNum", "letters", "numbers"):
            styles.setdefault(measure, style)

    labels: Dict[int, str] = {}
    for pos, measure in enumerate(sorted(styles)):
        style = styles[measure]
        if style == "measNum":
            labels[measure] = str(measure)
        elif style == "numbers":
            labels[measure] = str(pos + 1)
        else:
            letters = ""
            n = pos + 1
            while n:
                n, rem = divmod(n - 1, 26)
                letters = chr(ord("A") + rem) + letters
            labels[measure] = letters
    return labels


def _expression_category_and_text(
    measure: int,
    defn: Optional[Record],
    text_info: Optional[_ExprTextInfo],
    categories: Dict[int, str],
    rehearsal_labels: Dict[int, str],
    is_shape_expr: bool,
) -> Tuple[ObjectCategory, Optional[str]]:
    if is_shape_expr:
        return ObjectCategory.CUSTOM_LINE, None

    cat_id = field_int(defn.fields.get("categoryID")) if defn is not None else None
    cat_type = categories.get(cat_id, "") if cat_id is not None else ""
    printed = text_info.printed if text_info is not None else ""
    desc = _record_str(defn, "descStr") if defn is not None else ""

    if text_info is not None and text_info.is_rehearsal:
        return ObjectCategory.REHEARSAL_MARK, rehearsal_labels.get(measure) or None

    described = described_dynamic(desc)
    dyn_entry = dynamic_for(printed)
    if described is not None:
        return ObjectCategory.DYNAMIC, described.marking or printed or None
    if dyn_entry is not None and ((text_info is not None and text_info.in_music_font) or cat_type == DYNAMICS_CATEGORY):
        return ObjectCategory.DYNAMIC, dyn_entry.marking or printed or None

    if cat_type == "rehearsalMarks":
        return ObjectCategory.REHEARSAL_MARK, printed or None
    if cat_type == "dynamics":
        return ObjectCategory.DYNAMIC, printed or None
    if cat_type == "techniqueText":
        return ObjectCategory.TECHNIQUE_TEXT, printed or None
    if cat_type in ("expressiveText", "tempoMarks", "tempoAlts"):
        return ObjectCategory.EXPRESSION_TEXT, printed or None
    return ObjectCategory.EXPRESSION_TEXT, printed or None


def _extract_expression_overrides(
    doc: EnigmaDocument,
    staff_index_map: Dict[int, int],
    systems: Dict[int, Record],
    pages: Dict[int, Record],
    system_to_page: Dict[int, int],
    meas_to_sys: Dict[int, int],
) -> List[ObjectOverridePatch]:
    categories: Dict[int, str] = {}
    for rec in doc.others.of_tag("markingsCategory"):
        if not _is_score_record(rec):
            continue
        cid = field_int(rec.attrs.get("cmper"))
        ctype = _record_str(rec, "categoryType")
        if cid is not None and ctype:
            categories[cid] = ctype

    definitions: Dict[int, Record] = {}
    for rec in doc.others.of_tag("textExprDef"):
        if not _is_score_record(rec):
            continue
        cmper = field_int(rec.attrs.get("cmper"))
        if cmper is not None:
            definitions[cmper] = rec

    texts = _expression_texts(doc)
    rehearsal_labels = _rehearsal_labels(doc, definitions, texts)

    staffed_pairs: set[Tuple[int, int]] = set()
    for rec in doc.others.of_tag("measExprAssign"):
        if not _is_score_record(rec):
            continue
        staff = _record_int(rec, "staffAssign", 0)
        meas = field_int(rec.attrs.get("cmper"))
        expr_id = field_int(rec.fields.get("textExprID"))
        if staff > 0 and meas is not None and expr_id is not None:
            staffed_pairs.add((meas, expr_id))

    ordered_staff_ids = [s for s, _ in sorted(staff_index_map.items(), key=lambda kv: kv[1])]
    top_staff_id = ordered_staff_ids[0] if ordered_staff_ids else 1
    bottom_staff_id = ordered_staff_ids[-1] if ordered_staff_ids else top_staff_id

    overrides: List[ObjectOverridePatch] = []
    for rec in doc.others.of_tag("measExprAssign"):
        if not _is_score_record(rec) or _record_flag(rec, "hidden"):
            continue
        measure = field_int(rec.attrs.get("cmper"))
        if measure is None or measure < 1:
            continue

        dx_evpu = _record_int(rec, "horzEvpuOff", 0)
        dy_evpu = _record_int(rec, "vertOff", 0)
        if dx_evpu == 0 and dy_evpu == 0:
            continue

        text_expr_id = field_int(rec.fields.get("textExprID"))
        shape_expr_id = field_int(rec.fields.get("shapeExprID"))
        if not text_expr_id and not shape_expr_id:
            continue

        raw_staff = _record_int(rec, "staffAssign", 0)
        if raw_staff == -1:
            if text_expr_id and (measure, text_expr_id) in staffed_pairs:
                continue
            target_staff_id = top_staff_id
        elif raw_staff == -2:
            target_staff_id = bottom_staff_id
        elif raw_staff > 0:
            target_staff_id = raw_staff
        else:
            continue

        staff_idx = staff_index_map.get(target_staff_id)
        if staff_idx is None:
            continue

        edu_pos = max(0, _record_int(rec, "horzEduOff", 0))
        beat_pos = round(edu_pos / EDU_PER_QUARTER, 4)
        layer = _record_int(rec, "layer", 0)
        voice_idx = layer if 1 <= layer <= 4 else 1

        defn = definitions.get(text_expr_id) if text_expr_id else None
        text_info = texts.get(text_expr_id) if text_expr_id else None
        category, text_match = _expression_category_and_text(
            measure=measure,
            defn=defn,
            text_info=text_info,
            categories=categories,
            rehearsal_labels=rehearsal_labels,
            is_shape_expr=bool(shape_expr_id and not text_expr_id),
        )

        scale_pct = _staff_scale_pct(
            doc, systems, pages, system_to_page, meas_to_sys, measure, target_staff_id
        )
        overrides.append(
            ObjectOverridePatch(
                measure_number=measure,
                staff_index=staff_idx,
                voice_index=voice_idx,
                beat_position=beat_pos,
                category=category,
                text_match=text_match,
                dx_spaces=evpu_to_spaces(float(dx_evpu), scale_pct),
                dy_spaces=evpu_to_spaces(float(dy_evpu), scale_pct),
                is_custom_override=True,
            )
        )

    return overrides


def _smart_shape_category(shape_type: str) -> Optional[ObjectCategory]:
    if shape_type in _LYRIC_SHAPE_TYPES:
        return None
    if shape_type in _SLUR_TYPES:
        return ObjectCategory.SLUR
    if shape_type in _HAIRPIN_TYPES:
        return ObjectCategory.HAIRPIN
    return ObjectCategory.CUSTOM_LINE


def _extract_smart_shape_overrides(
    doc: EnigmaDocument,
    staff_index_map: Dict[int, int],
    locations: Dict[int, Tuple[EntryLocation, ...]],
    entry_beats: Dict[Tuple[int, int, int, int], float],
    systems: Dict[int, Record],
    pages: Dict[int, Record],
    system_to_page: Dict[int, int],
    meas_to_sys: Dict[int, int],
) -> List[ObjectOverridePatch]:
    overrides: List[ObjectOverridePatch] = []
    for rec in doc.others.of_tag("smartShape"):
        if not _is_score_record(rec) or _record_flag(rec, "hidden"):
            continue
        shape_type = _record_str(rec, "shapeType", "")
        category = _smart_shape_category(shape_type)
        if category is None:
            continue

        start_seg = _nested_record(rec, "startTermSeg")
        if start_seg is None:
            continue
        end_pt = _nested_record(start_seg, "endPt")
        end_pt_adj = _nested_record(start_seg, "endPtAdj")
        if end_pt is None or end_pt_adj is None or not _record_flag(end_pt_adj, "on"):
            continue

        dx_evpu = _record_int(end_pt_adj, "x", 0)
        dy_evpu = _record_int(end_pt_adj, "y", 0)
        if dx_evpu == 0 and dy_evpu == 0:
            continue

        entry_num = _record_int(end_pt, "entryNum", 0)
        staff_id = _record_int(end_pt, "inst", 0)
        measure = _record_int(end_pt, "meas", 0)
        voice_idx = 1
        beat_pos = round(max(0, _record_int(end_pt, "edu", 0)) / EDU_PER_QUARTER, 4)

        if entry_num > 0 and entry_num in locations:
            matched_loc = next(
                (loc for loc in locations[entry_num] if loc.staff == staff_id and loc.measure == measure),
                locations[entry_num][0],
            )
            staff_id = matched_loc.staff
            measure = matched_loc.measure
            voice_idx = matched_loc.layer if 1 <= matched_loc.layer <= 4 else 1
            beat_pos = entry_beats.get(
                (entry_num, matched_loc.staff, matched_loc.measure, matched_loc.layer),
                beat_pos,
            )

        if measure < 1 or staff_id not in staff_index_map:
            continue

        scale_pct = _staff_scale_pct(
            doc, systems, pages, system_to_page, meas_to_sys, measure, staff_id
        )
        overrides.append(
            ObjectOverridePatch(
                measure_number=measure,
                staff_index=staff_index_map[staff_id],
                voice_index=voice_idx,
                beat_position=beat_pos,
                category=category,
                text_match=None,
                dx_spaces=evpu_to_spaces(float(dx_evpu), scale_pct),
                dy_spaces=evpu_to_spaces(float(dy_evpu), scale_pct),
                is_custom_override=True,
            )
        )

    return overrides


def _extract_tuplet_overrides(
    doc: EnigmaDocument,
    staff_index_map: Dict[int, int],
    locations: Dict[int, Tuple[EntryLocation, ...]],
    entry_beats: Dict[Tuple[int, int, int, int], float],
    systems: Dict[int, Record],
    pages: Dict[int, Record],
    system_to_page: Dict[int, int],
    meas_to_sys: Dict[int, int],
) -> List[ObjectOverridePatch]:
    overrides: List[ObjectOverridePatch] = []
    for rec in doc.details.of_tag("tupletDef"):
        if not _is_score_record(rec) or _record_flag(rec, "hidden"):
            continue
        entnum = field_int(rec.attrs.get("entnum"))
        if entnum is None or entnum not in locations:
            continue

        dx_evpu = _record_int(rec, "tupOffX", 0) + _record_int(rec, "brackOffX", 0)
        dy_evpu = _record_int(rec, "tupOffY", 0) + _record_int(rec, "brackOffY", 0)
        if dx_evpu == 0 and dy_evpu == 0:
            continue

        for loc in locations[entnum]:
            if loc.staff not in staff_index_map or loc.measure < 1:
                continue
            voice_idx = loc.layer if 1 <= loc.layer <= 4 else 1
            beat_pos = entry_beats.get((entnum, loc.staff, loc.measure, loc.layer), 0.0)
            scale_pct = _staff_scale_pct(
                doc, systems, pages, system_to_page, meas_to_sys, loc.measure, loc.staff
            )
            overrides.append(
                ObjectOverridePatch(
                    measure_number=loc.measure,
                    staff_index=staff_index_map[loc.staff],
                    voice_index=voice_idx,
                    beat_position=beat_pos,
                    category=ObjectCategory.TUPLET_BRACKET,
                    text_match=None,
                    dx_spaces=evpu_to_spaces(float(dx_evpu), scale_pct),
                    dy_spaces=evpu_to_spaces(float(dy_evpu), scale_pct),
                    is_custom_override=True,
                )
            )

    return overrides


class BridgeInputError(Exception):
    def __init__(self, message: str, error_type: str = "BridgeInputError") -> None:
        super().__init__(message)
        self.error_type = error_type


def _translate_input_error(musx_path: Path, exc: Exception) -> BridgeInputError:
    name = musx_path.name
    exc_name = type(exc).__name__
    detail = str(exc)

    if isinstance(exc, BridgeInputError):
        return exc
    if isinstance(exc, CorruptContainerError):
        if "no score.dat" in detail.lower():
            return BridgeInputError(
                f"Cannot convert '{name}': archive is missing 'score.dat' (metadata-only or incomplete .musx file).",
                error_type=exc_name,
            )
        return BridgeInputError(
            f"Cannot convert '{name}': corrupt or invalid .musx container ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, NotFinaleFileError):
        return BridgeInputError(
            f"Cannot convert '{name}': file is not a valid Finale .musx archive ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, CorruptScoreError):
        lower = detail.lower()
        if "not a gzip stream" in lower:
            return BridgeInputError(
                f"Cannot convert '{name}': score.dat payload is corrupt or not a valid encrypted Finale score.",
                error_type=exc_name,
            )
        if "truncated gzip" in lower or "failed to inflate" in lower:
            return BridgeInputError(
                f"Cannot convert '{name}': score.dat stream is truncated or failed to decompress ({detail}).",
                error_type=exc_name,
            )
        return BridgeInputError(
            f"Cannot convert '{name}': corrupt Finale score data ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, MalformedEnigmaError):
        return BridgeInputError(
            f"Cannot convert '{name}': malformed EnigmaXML inside score.dat ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, MalformedScoreError):
        return BridgeInputError(
            f"Cannot convert '{name}': inconsistent Finale score structure ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, UnsupportedKeyError):
        return BridgeInputError(
            f"Cannot convert '{name}': unsupported key signature ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, ExportError):
        return BridgeInputError(
            f"Cannot convert '{name}': failed to build MusicXML ({detail}).",
            error_type=exc_name,
        )
    if isinstance(exc, FinaleFileError):
        return BridgeInputError(
            f"Cannot convert '{name}': {detail}",
            error_type=exc_name,
        )
    if isinstance(exc, IsADirectoryError):
        return BridgeInputError(
            f"Input path is a directory, expected a .musx file: {musx_path}",
            error_type=exc_name,
        )
    if isinstance(exc, PermissionError):
        return BridgeInputError(
            f"Permission denied reading '{musx_path}': {detail}",
            error_type=exc_name,
        )
    if isinstance(exc, OSError):
        return BridgeInputError(
            f"Failed to read '{musx_path}': {detail}",
            error_type=exc_name,
        )
    return BridgeInputError(
        f"Failed to convert '{name}': {detail}",
        error_type=exc_name,
    )


def _format_int_preview(values: List[int], limit: int = 10) -> str:
    ordered = sorted(set(values))
    if len(ordered) <= limit:
        return ", ".join(str(v) for v in ordered)
    shown = ", ".join(str(v) for v in ordered[:limit])
    return f"{shown}, ... ({len(ordered)} total)"


def _collect_frame_entries(
    others: OthersPool,
    entry_next_map: Dict[int, Optional[int]],
    frame_cmper: int,
    target: set[int],
) -> None:
    frame_specs = tuple(
        f for f in others.all_with("frameSpec", frame_cmper) if "part" not in f.attrs
    )
    for frame_spec in frame_specs:
        start_val = field_int(frame_spec.fields.get("startEntry"))
        end_val = field_int(frame_spec.fields.get("endEntry"))
        if start_val is None or end_val is None:
            continue
        cur: Optional[int] = start_val
        seen_chain: set[int] = set()
        while cur is not None and cur not in seen_chain and len(seen_chain) <= 1_000_000:
            if cur not in entry_next_map:
                break
            seen_chain.add(cur)
            target.add(cur)
            if cur == end_val:
                break
            cur = entry_next_map.get(cur)


def _is_valid_tuplet_def(rec: Record) -> bool:
    for key in ("symbolicNum", "symbolicDur", "refNum", "refDur"):
        raw = rec.fields.get(key)
        if not isinstance(raw, str):
            return False
        val = field_int(raw)
        if val is None or val <= 0:
            return False
    return True


def _normalize_enigma_document(doc: EnigmaDocument) -> Tuple[EnigmaDocument, List[str]]:
    warnings: List[str] = []
    others_changed = False
    details_changed = False
    entries_changed = False

    keyless_measures: List[int] = []
    unsupported_key_items: List[Tuple[int, str]] = []
    new_others_records: List[Record] = []

    for rec in doc.others.records:
        if rec.tag == "measSpec" and _is_score_record(rec):
            meas_num = field_int(rec.attrs.get("cmper"))
            key_sig = rec.fields.get("keySig")
            if isinstance(key_sig, Record):
                raw_key_str = key_sig.fields.get("key")
                if "keyless" in key_sig.fields or not isinstance(raw_key_str, str):
                    new_fields = {k: v for k, v in rec.fields.items() if k != "keySig"}
                    rec = replace(rec, fields=new_fields)
                    others_changed = True
                    if meas_num is not None:
                        keyless_measures.append(meas_num)
                else:
                    try:
                        raw_key = int(raw_key_str)
                        decode_key(raw_key)
                    except (ValueError, UnsupportedKeyError):
                        new_fields = {k: v for k, v in rec.fields.items() if k != "keySig"}
                        rec = replace(rec, fields=new_fields)
                        others_changed = True
                        if meas_num is not None:
                            unsupported_key_items.append((meas_num, raw_key_str))
        new_others_records.append(rec)

    others_pool = OthersPool(tuple(new_others_records)) if others_changed else doc.others

    valid_measures = {
        meas_num
        for rec in others_pool.of_tag("measSpec")
        if _is_score_record(rec)
        for meas_num in [field_int(rec.attrs.get("cmper"))]
        if meas_num is not None
    }

    entry_next_map: Dict[int, Optional[int]] = {}
    for rec in doc.entries.records:
        entnum = field_int(rec.attrs.get("entnum"))
        if entnum is not None:
            entry_next_map[entnum] = field_int(rec.attrs.get("next"))

    dropped_studio_measures: List[int] = []
    dropped_studio_frames: List[int] = []
    kept_frames: List[int] = []
    prelim_details: List[Record] = []

    for rec in doc.details.records:
        if rec.tag == "gfhold" and _is_score_record(rec):
            staff = field_int(rec.attrs.get("cmper1"))
            measure = field_int(rec.attrs.get("cmper2"))
            frame_ids = [
                f_id
                for field_name in ("frame1", "frame2", "frame3", "frame4")
                for f_id in [field_int(rec.fields.get(field_name))]
                if f_id is not None and f_id > 0
            ]
            if staff == RESERVED_STAFF and valid_measures and (measure is None or measure not in valid_measures):
                details_changed = True
                if measure is not None:
                    dropped_studio_measures.append(measure)
                dropped_studio_frames.extend(frame_ids)
                continue
            kept_frames.extend(frame_ids)
        prelim_details.append(rec)

    reachable_entries: set[int] = set()
    for frame_id in kept_frames:
        _collect_frame_entries(others_pool, entry_next_map, frame_id, reachable_entries)

    studio_only_entries: set[int] = set()
    for frame_id in dropped_studio_frames:
        _collect_frame_entries(others_pool, entry_next_map, frame_id, studio_only_entries)
    studio_only_entries -= reachable_entries

    dropped_entnums: set[int] = set()
    orphan_entnums: List[int] = []
    surviving_entries: List[Record] = []
    for rec in doc.entries.records:
        entnum = field_int(rec.attrs.get("entnum"))
        if entnum is not None and entnum not in reachable_entries:
            entries_changed = True
            dropped_entnums.add(entnum)
            if entnum not in studio_only_entries:
                orphan_entnums.append(entnum)
            continue
        surviving_entries.append(rec)

    if dropped_entnums:
        repaired_entries: List[Record] = []
        for rec in surviving_entries:
            new_attrs = dict(rec.attrs)
            attr_changed = False
            for link in ("prev", "next"):
                link_id = field_int(new_attrs.get(link))
                if link_id is not None and link_id != 0 and link_id in dropped_entnums:
                    new_attrs[link] = "0"
                    attr_changed = True
            repaired_entries.append(replace(rec, attrs=new_attrs) if attr_changed else rec)
        surviving_entries = repaired_entries

    invalid_tuplet_entries: List[int] = []
    final_details: List[Record] = []
    for rec in prelim_details:
        if rec.tag == "tupletDef" and _is_score_record(rec):
            entnum = field_int(rec.attrs.get("entnum"))
            if entnum is not None and entnum in dropped_entnums:
                details_changed = True
                continue
            if not _is_valid_tuplet_def(rec):
                details_changed = True
                if entnum is not None:
                    invalid_tuplet_entries.append(entnum)
                continue
        final_details.append(rec)

    if keyless_measures:
        warnings.append(
            f"Normalized keyless signature(s) to C major in measure(s): {_format_int_preview(keyless_measures)}."
        )
    if unsupported_key_items:
        measures = [m for m, _ in unsupported_key_items]
        warnings.append(
            f"Unsupported custom/microtonal key signature(s) in measure(s) {_format_int_preview(measures)} "
            "fell back to C major; review pitches in Sibelius."
        )
    if dropped_studio_measures:
        warnings.append(
            f"Ignored Studio View (staff {RESERVED_STAFF}) records outside score measures: "
            f"{_format_int_preview(dropped_studio_measures)}."
        )
    if orphan_entnums:
        warnings.append(
            f"Stripped {len(orphan_entnums)} unplaced orphan entry record(s) "
            f"({_format_int_preview(orphan_entnums)}) not referenced by any measure frame."
        )
    if invalid_tuplet_entries:
        warnings.append(
            f"Ignored {len(invalid_tuplet_entries)} incomplete tuplet definition(s) missing positive ratio fields "
            f"(entries: {_format_int_preview(invalid_tuplet_entries)})."
        )

    if not (others_changed or details_changed or entries_changed):
        return doc, warnings

    normalized = EnigmaDocument(
        version=doc.version,
        header=doc.header,
        mappings=doc.mappings,
        options=doc.options,
        others=others_pool,
        details=DetailsPool(tuple(final_details)) if details_changed else doc.details,
        entries=EntriesPool(tuple(surviving_entries)) if entries_changed else doc.entries,
        texts=doc.texts,
    )
    return normalized, warnings


def extract_manifest_from_document(
    doc: EnigmaDocument,
    source_filename: str,
    preset: PresetMode = PresetMode.HYBRID,
    initial_warnings: Optional[List[str]] = None,
) -> PatchManifest:
    warnings: List[str] = list(initial_warnings or ())
    if initial_warnings is None:
        doc, norm_warnings = _normalize_enigma_document(doc)
        warnings.extend(norm_warnings)
    locations = locate_entries(doc)
    staff_index_map = _score_staff_index_map(doc, locations)
    systems, pages, system_to_page = _extract_systems_and_pages(doc)
    meas_to_sys = _build_measure_system_map(systems)
    entry_beats = _entry_beat_offsets(doc)

    page_geometry = _extract_page_geometry(doc, systems, pages, warnings)
    measure_breaks = _extract_measure_breaks(doc, systems, pages)

    overrides: List[ObjectOverridePatch] = []
    overrides.extend(
        _extract_expression_overrides(
            doc, staff_index_map, systems, pages, system_to_page, meas_to_sys
        )
    )
    overrides.extend(
        _extract_smart_shape_overrides(
            doc, staff_index_map, locations, entry_beats, systems, pages, system_to_page, meas_to_sys
        )
    )
    overrides.extend(
        _extract_tuplet_overrides(
            doc, staff_index_map, locations, entry_beats, systems, pages, system_to_page, meas_to_sys
        )
    )

    overrides.sort(
        key=lambda o: (
            o.measure_number,
            o.staff_index,
            o.voice_index,
            o.beat_position,
            o.category.value,
            o.text_match or "",
        )
    )

    return PatchManifest(
        source_filename=source_filename,
        preset_mode=preset,
        page_geometry=page_geometry,
        measure_breaks=measure_breaks,
        object_overrides=overrides,
        warnings=warnings,
    )


def extract_and_convert(
    musx_path: Path,
    output_dir: Path,
    preset: PresetMode = PresetMode.HYBRID,
) -> Tuple[Path, Path]:
    if not musx_path.exists():
        raise FileNotFoundError(f"Input Finale score not found: {musx_path}")
    if musx_path.is_dir():
        raise BridgeInputError(
            f"Input path is a directory, expected a .musx file: {musx_path}",
            error_type="IsADirectoryError",
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = musx_path.stem
    mxl_out = output_dir / f"{stem}.mxl"
    manifest_out = output_dir / f"{stem}_manifest.json"

    try:
        raw_doc = read_document(musx_path)
        doc, norm_warnings = _normalize_enigma_document(raw_doc)
        score = build_score(doc)
        manifest = extract_manifest_from_document(
            doc,
            musx_path.name,
            preset=preset,
            initial_warnings=norm_warnings,
        )
        _write_compressed_mxl(to_musicxml(score), mxl_out)
        manifest_out.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    except FileNotFoundError:
        raise
    except Exception as exc:
        raise _translate_input_error(musx_path, exc) from exc

    return mxl_out, manifest_out


def extract_from_musx(
    musx_path: Path,
    output_dir: Path,
    preset: PresetMode = PresetMode.HYBRID,
) -> Tuple[Path, Path]:
    return extract_and_convert(musx_path, output_dir, preset=preset)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extract .mxl and layout manifest from .musx")
    parser.add_argument("musx_file", type=Path)
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("./out"))
    parser.add_argument("--preset", choices=["strict", "hybrid"], default="hybrid")
    args = parser.parse_args()

    try:
        mxl_path, json_path = extract_and_convert(
            args.musx_file, args.output_dir, PresetMode(args.preset)
        )
    except (BridgeInputError, FileNotFoundError, FinaleFileError, OSError, ValueError) as exc:
        print(json.dumps({"stage": "error", "message": str(exc), "error_type": type(exc).__name__}))
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"mxl": str(mxl_path), "manifest": str(json_path)}))

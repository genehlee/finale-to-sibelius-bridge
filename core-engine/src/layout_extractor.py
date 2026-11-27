import argparse
import json
import math
import re
import sys
import zipfile
from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from io import BytesIO
from statistics import median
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
from finale_file_parser.enigma.beams import BeamedNote, beams_for
from finale_file_parser.enigma.groups import staff_order
from finale_file_parser.enigma.key import UnsupportedKeyError, decode_key
from finale_file_parser.enigma.location import EntryLocation, MalformedScoreError, locate_entries
from finale_file_parser.enigma.music import Note, read_entry
from finale_file_parser.enigma.pitch import (
    StaffTransposition,
    read_transposition,
    spell_note,
)
from lxml import etree

from mxl_enhancer import enhance_musicxml_tree
from notation_extras import (
    compute_entry_beat_offsets_with_v2,
    prepare_export_safety,
    split_voice2_document,
)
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
    staves = ordered + sorted(present - set(ordered))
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

    right_page_left: Optional[float] = None
    right_page_right: Optional[float] = None
    first_indent_mm: Optional[float] = None
    sub_indent_mm: Optional[float] = None
    spaces_between_systems: Optional[float] = None
    if score_fmt is not None:
        if _record_flag(score_fmt, "facingPages"):
            if "rightPageMarginLeft" in score_fmt.fields:
                right_page_left = evpu_to_spaces(abs(_record_int(score_fmt, "rightPageMarginLeft", 0)), margin_scale_pct)
            if "rightPageMarginRight" in score_fmt.fields:
                right_page_right = evpu_to_spaces(abs(_record_int(score_fmt, "rightPageMarginRight", 0)), margin_scale_pct)
        if _record_flag(score_fmt, "differentFirstSysMargin") and "firstSysMarginLeft" in score_fmt.fields:
            val = _record_int(score_fmt, "firstSysMarginLeft", -1)
            if val >= 0:
                first_indent_mm = evpu_to_mm(val * (page_pct / 100.0))
        if "sysMarginLeft" in score_fmt.fields:
            val = _record_int(score_fmt, "sysMarginLeft", -1)
            if val >= 0:
                sub_indent_mm = evpu_to_mm(val * (page_pct / 100.0))
        if any(k in score_fmt.fields for k in ("sysDistanceBetween", "sysMarginTop", "sysMarginBottom")):
            sys_dist = abs(_record_int(score_fmt, "sysDistanceBetween", 0))
            sys_top = abs(_record_int(score_fmt, "sysMarginTop", 0))
            sys_bot_raw = abs(_record_int(score_fmt, "sysMarginBottom", 0))
            sys_bot = max(0, sys_bot_raw - int(EVPU_PER_SPACE * STANDARD_STAFF_SPACES))
            total_sys_evpu = sys_dist + sys_top + sys_bot
            if total_sys_evpu > 0:
                spaces_between_systems = round(total_sys_evpu / EVPU_PER_SPACE, 4)

    dist_values: List[int] = []
    for rec in doc.others.of_tag("instUsed"):
        if _is_score_record(rec) and rec.attrs.get("cmper") == "0" and "distFromTop" in rec.fields:
            dist_values.append(_record_int(rec, "distFromTop", 0))
    spaces_between_staves: Optional[float] = None
    if len(dist_values) >= 2:
        gaps = [
            round(abs(dist_values[i + 1] - dist_values[i]) / EVPU_PER_SPACE - STANDARD_STAFF_SPACES, 4)
            for i in range(len(dist_values) - 1)
            if abs(dist_values[i + 1] - dist_values[i]) > 0
        ]
        positive_gaps = [g for g in gaps if g >= 1.0]
        if positive_gaps:
            spaces_between_staves = round(float(median(positive_gaps)), 4)

    return PageGeometry(
        page_width_mm=evpu_to_mm(width_evpu) if width_evpu > 0 else defaults.page_width_mm,
        page_height_mm=evpu_to_mm(height_evpu) if height_evpu > 0 else defaults.page_height_mm,
        staff_size_mm=staff_size_mm,
        top_margin_spaces=evpu_to_spaces(marg_top, margin_scale_pct) if has_margins else defaults.top_margin_spaces,
        bottom_margin_spaces=evpu_to_spaces(marg_bottom, margin_scale_pct) if has_margins else defaults.bottom_margin_spaces,
        left_margin_spaces=evpu_to_spaces(marg_left, margin_scale_pct) if has_margins else defaults.left_margin_spaces,
        right_margin_spaces=evpu_to_spaces(marg_right, margin_scale_pct) if has_margins else defaults.right_margin_spaces,
        right_page_left_margin_spaces=right_page_left,
        right_page_right_margin_spaces=right_page_right,
        first_system_indent_mm=first_indent_mm,
        subsequent_system_indent_mm=sub_indent_mm,
        spaces_between_staves=spaces_between_staves,
        spaces_between_systems=spaces_between_systems,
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
    return compute_entry_beat_offsets_with_v2(doc)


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


def _resolve_smart_shape_endpoint(
    seg: Optional[Record],
    locations: Dict[int, Tuple[EntryLocation, ...]],
    entry_beats: Dict[Tuple[int, int, int, int], float],
    default_staff_id: int = 0,
) -> Optional[Tuple[int, int, int, float, int, int]]:
    if seg is None:
        return None
    end_pt = _nested_record(seg, "endPt")
    if end_pt is None:
        return None

    entry_num = _record_int(end_pt, "entryNum", 0)
    staff_id = _record_int(end_pt, "inst", default_staff_id)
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

    dx_evpu = 0
    dy_evpu = 0
    end_pt_adj = _nested_record(seg, "endPtAdj")
    if end_pt_adj is not None and _record_flag(end_pt_adj, "on"):
        dx_evpu = _record_int(end_pt_adj, "x", 0)
        dy_evpu = _record_int(end_pt_adj, "y", 0)

    return staff_id, measure, voice_idx, beat_pos, dx_evpu, dy_evpu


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

        start_info = _resolve_smart_shape_endpoint(
            _nested_record(rec, "startTermSeg"), locations, entry_beats
        )
        if start_info is None:
            continue
        staff_id, measure, voice_idx, beat_pos, dx_evpu, dy_evpu = start_info

        end_info = _resolve_smart_shape_endpoint(
            _nested_record(rec, "endTermSeg"), locations, entry_beats, default_staff_id=staff_id
        )
        end_measure: Optional[int] = None
        end_beat: Optional[float] = None
        rh_dx_evpu = 0
        rh_dy_evpu = 0
        if end_info is not None:
            e_staff, e_meas, _e_voice, e_beat, rh_dx_evpu, rh_dy_evpu = end_info
            if e_meas >= 1 and (e_staff == 0 or e_staff == staff_id):
                end_measure = e_meas
                end_beat = e_beat

        if dx_evpu == 0 and dy_evpu == 0 and rh_dx_evpu == 0 and rh_dy_evpu == 0:
            continue
        if measure < 1 or staff_id not in staff_index_map:
            continue

        start_scale_pct = _staff_scale_pct(
            doc, systems, pages, system_to_page, meas_to_sys, measure, staff_id
        )
        end_scale_pct = (
            _staff_scale_pct(
                doc, systems, pages, system_to_page, meas_to_sys, end_measure, staff_id
            )
            if end_measure is not None
            else start_scale_pct
        )
        overrides.append(
            ObjectOverridePatch(
                measure_number=measure,
                staff_index=staff_index_map[staff_id],
                voice_index=voice_idx,
                beat_position=beat_pos,
                end_measure_number=end_measure,
                end_beat_position=end_beat,
                category=category,
                text_match=None,
                dx_spaces=evpu_to_spaces(float(dx_evpu), start_scale_pct),
                dy_spaces=evpu_to_spaces(float(dy_evpu), start_scale_pct),
                rh_dx_spaces=evpu_to_spaces(float(rh_dx_evpu), end_scale_pct),
                rh_dy_spaces=evpu_to_spaces(float(rh_dy_evpu), end_scale_pct),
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

    supported_artic_chars = {46, 62, 45, 94, 44, 249, 223, 85, 117, 103, 109}
    artic_chars = {
        field_int(r.attrs.get("cmper")): field_int(r.fields.get("charMain"))
        for r in doc.others.of_tag("articDef")
        if _is_score_record(r)
    }
    unmapped_artic_count = 0
    unmapped_artic_defs: set[int] = set()
    for r in doc.details.of_tag("articAssign"):
        if not _is_score_record(r):
            continue
        def_id = field_int(r.fields.get("articDef"))
        ch = artic_chars.get(def_id) if def_id is not None else None
        if ch is not None and ch not in supported_artic_chars:
            unmapped_artic_count += 1
            if def_id is not None:
                unmapped_artic_defs.add(def_id)
    if unmapped_artic_count:
        warnings.append(
            f"Omitted {unmapped_artic_count} articulation assignment(s) with unmapped glyph IDs "
            f"(articDef {_format_int_preview(sorted(unmapped_artic_defs))})."
        )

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


def _positioned_rests(doc: EnigmaDocument) -> dict[int, Note]:
    if doc.version == "mus":
        return {}
    rests = {}
    for record in doc.entries.of_tag("entry"):
        if "isNote" not in record.fields and record.fields.get("numNotes") == "1":
            entry = read_entry(record)
            rests[entry.entnum] = entry.notes[0]
    return rests


def _append_transpose(attributes: etree._Element, transposition: StaffTransposition) -> None:
    interval = transposition.interval
    octaves, steps = divmod(abs(interval), 7)
    sign = -1 if interval >= 0 else 1
    octave_change = sign * octaves
    semitones = (7 * transposition.adjust) % 12 + 12 * (interval // 7)
    transpose = etree.SubElement(attributes, "transpose")
    etree.SubElement(transpose, "diatonic").text = str(sign * steps)
    etree.SubElement(transpose, "chromatic").text = str(-semitones - 12 * octave_change)
    if octave_change:
        etree.SubElement(transpose, "octave-change").text = str(octave_change)


def _restore_note_ties(note: etree._Element, source: Note) -> None:
    directions = {kind for kind, present in (("start", source.tie_start), ("stop", source.tie_end)) if present}
    for tie in note.findall("tie"):
        if tie.get("type") not in directions:
            note.remove(tie)
    notations = note.find("notations")
    if notations is not None:
        for tie in notations.findall("tied"):
            if tie.get("type") not in directions:
                notations.remove(tie)
        if not len(notations):
            note.remove(notations)


_ALTER_TO_ACCIDENTAL = {
    -2: "flat-flat",
    -1: "flat",
    0: "natural",
    1: "sharp",
    2: "double-sharp",
}
_BEFORE_ACCIDENTAL_TAGS = frozenset(
    {"grace", "chord", "pitch", "rest", "duration", "tie", "instrument", "voice", "type", "dot"}
)
_BEFORE_BEAM_TAGS = frozenset(
    {"grace", "chord", "pitch", "rest", "duration", "tie", "instrument", "voice", "type", "dot", "accidental", "time-modification", "stem", "notehead", "staff"}
)


def _insert_accidental(note_el: etree._Element, alter: int, note_rec: Optional[Record]) -> None:
    if note_el.find("accidental") is not None:
        return
    acc_name = _ALTER_TO_ACCIDENTAL.get(alter)
    if acc_name is None:
        return
    attrs: Dict[str, str] = {}
    if note_rec is not None and _record_flag(note_rec, "parenAcci"):
        attrs["parentheses"] = "yes"
    acc_el = etree.Element("accidental", attrs)
    acc_el.text = acc_name
    insert_idx = len(note_el)
    for idx, child in enumerate(note_el):
        if child.tag not in _BEFORE_ACCIDENTAL_TAGS:
            insert_idx = idx
            break
    note_el.insert(insert_idx, acc_el)


def _set_note_beams(note_el: etree._Element, beams: Tuple[object, ...]) -> None:
    for old in note_el.findall("beam"):
        note_el.remove(old)
    if not beams:
        return
    insert_idx = len(note_el)
    for idx, child in enumerate(note_el):
        if child.tag not in _BEFORE_BEAM_TAGS:
            insert_idx = idx
            break
    for offset, beam in enumerate(beams):
        el = etree.Element("beam", {"number": str(beam.number)})
        el.text = beam.type
        note_el.insert(insert_idx + offset, el)


def _insert_note_stem(note_el: etree._Element, direction: str) -> None:
    if note_el.find("stem") is not None:
        return
    stem = etree.Element("stem")
    stem.text = direction
    insert_idx = len(note_el)
    for idx, child in enumerate(note_el):
        if child.tag in {"notehead", "staff", "beam", "notations", "lyric"}:
            insert_idx = idx
            break
    note_el.insert(insert_idx, stem)


def _apply_entry_size(note_el: etree._Element, percent: int) -> None:
    type_el = note_el.find("type")
    if type_el is None:
        return
    if percent < 90:
        type_el.set("size", "cue")
    elif percent > 110:
        type_el.set("size", "large")


def _note_records_for_entry(record: Record) -> Tuple[Record, ...]:
    raw = record.fields.get("note")
    if isinstance(raw, Record):
        return (raw,)
    if isinstance(raw, tuple):
        return tuple(r for r in raw if isinstance(r, Record))
    return ()


def _compute_beams_with_sec_and_hooks(
    entries: List[Tuple[int, EntryLocation]],
    indices: List[int],
    records: Dict[int, Record],
    rests: dict[int, Note],
) -> List[Tuple[object, ...]]:
    from finale_file_parser.ir import Beam as IrBeam

    beamed_notes = []
    sec_breaks = []
    written_durs = []
    for idx in indices:
        entnum, _ = entries[idx]
        rec = records[entnum]
        parsed = read_entry(rec)
        w_dur = Fraction(parsed.duration.edu, 4096)
        beamed_notes.append(
            BeamedNote(
                written_duration=w_dur,
                dots=parsed.duration.dots,
                is_rest=(parsed.is_rest or entnum in rests),
                starts_group="beam" in rec.fields,
            )
        )
        sec_breaks.append("secBeam" in rec.fields)
        written_durs.append(w_dur)

    base_beams = beams_for(beamed_notes)
    has_sec = any(sec_breaks)
    has_mid_hook = any(
        any(b.type == "backward hook" for b in b_tuple) and pos + 1 < len(base_beams) and base_beams[pos + 1]
        for pos, b_tuple in enumerate(base_beams)
    )
    if not has_sec and not has_mid_hook:
        return base_beams

    # Recompute runs cleanly when secBeam or mid-group hooks appear
    out: List[List[IrBeam]] = [[] for _ in indices]
    # Primary beam groups match level 1 runs in base_beams
    groups: List[List[int]] = []
    cur_group: List[int] = []
    for pos, b_tuple in enumerate(base_beams):
        lvl1 = next((b.type for b in b_tuple if b.number == 1), None)
        if lvl1 == "begin":
            cur_group = [pos]
            groups.append(cur_group)
        elif lvl1 in ("continue", "end"):
            if cur_group:
                cur_group.append(pos)
            if lvl1 == "end":
                cur_group = []

    for grp in groups:
        if len(grp) < 2:
            continue
        # Copy level 1 beams
        for k, pos in enumerate(grp):
            out[pos].append(IrBeam(number=1, type="begin" if k == 0 else ("end" if k == len(grp) - 1 else "continue")))

        # Cumulative written offsets from start of primary beam group
        rel_offsets: List[Fraction] = []
        acc = Fraction(0)
        for pos in grp:
            rel_offsets.append(acc)
            acc += written_durs[pos]

        # Secondary levels (2+) from base_beams max level
        levels_in_grp = [max((b.number for b in base_beams[pos]), default=1) for pos in grp]
        max_lvl = max(levels_in_grp)
        for lvl in range(2, max_lvl + 1):
            # Split into consecutive runs where levels_in_grp[k] >= lvl, breaking at sec_breaks
            runs: List[List[int]] = []
            cur_run: List[int] = []
            for k, pos in enumerate(grp):
                if levels_in_grp[k] >= lvl:
                    if sec_breaks[pos] and cur_run:
                        runs.append(cur_run)
                        cur_run = []
                    cur_run.append(k)
                else:
                    if cur_run:
                        runs.append(cur_run)
                        cur_run = []
            if cur_run:
                runs.append(cur_run)

            for run in runs:
                if len(run) >= 2:
                    for j, k in enumerate(run):
                        b_type = "begin" if j == 0 else ("end" if j == len(run) - 1 else "continue")
                        out[grp[k]].append(IrBeam(number=lvl, type=b_type))
                else:
                    k = run[0]
                    pos = grp[k]
                    if k == 0:
                        hook = "forward hook"
                    elif k == len(grp) - 1:
                        hook = "backward hook"
                    else:
                        # Rhythmic subdivision alignment: if note begins an aligned pair with next note
                        note_dur = written_durs[pos]
                        hook = "forward hook" if (rel_offsets[k] % (note_dur * 2)) == 0 else "backward hook"
                    out[pos].append(IrBeam(number=lvl, type=hook))

    return [tuple(b_list) for b_list in out]


def _recompute_grace_and_principal_beams(
    entries: List[Tuple[int, EntryLocation]],
    events: List[List[etree._Element]],
    records: Dict[int, Record],
    rests: dict[int, Note],
    slash_flagged_grace: bool,
) -> None:
    has_grace = any("graceNote" in records[entnum].fields for entnum, _ in entries)
    has_sec = any("secBeam" in records[entnum].fields for entnum, _ in entries)
    has_hook = any(
        any(b.text == "backward hook" for b in ev[0].findall("beam"))
        for ev in events
    )
    if not has_grace and not has_sec and not has_hook:
        return

    principal_indices: List[int] = []
    grace_runs: List[List[int]] = []
    cur_grace: List[int] = []
    for idx, (entnum, _) in enumerate(entries):
        rec = records[entnum]
        if "graceNote" in rec.fields:
            cur_grace.append(idx)
        else:
            if cur_grace:
                grace_runs.append(cur_grace)
                cur_grace = []
            principal_indices.append(idx)
    if cur_grace:
        grace_runs.append(cur_grace)

    def _to_beamed(idx: int) -> BeamedNote:
        entnum, _ = entries[idx]
        rec = records[entnum]
        parsed = read_entry(rec)
        return BeamedNote(
            written_duration=Fraction(parsed.duration.edu, 4096),
            dots=parsed.duration.dots,
            is_rest=(parsed.is_rest or entnum in rests),
            starts_group="beam" in rec.fields,
        )

    if principal_indices:
        p_beams = _compute_beams_with_sec_and_hooks(entries, principal_indices, records, rests)
        for idx, b_list in zip(principal_indices, p_beams, strict=True):
            _set_note_beams(events[idx][0], b_list)

    for run in grace_runs:
        g_beams = beams_for([_to_beamed(idx) for idx in run]) if len(run) >= 2 else [() for _ in run]
        for idx, b_list in zip(run, g_beams, strict=True):
            note_el = events[idx][0]
            _set_note_beams(note_el, b_list)
            entnum, _ = entries[idx]
            rec = records[entnum]
            grace_el = note_el.find("grace")
            if grace_el is not None and not b_list:
                parsed = read_entry(rec)
                if parsed.duration.edu <= 512 and (slash_flagged_grace or _record_flag(rec, "slashGrace")):
                    grace_el.set("slash", "yes")


def _sanitize_positioned_rests_for_export(
    doc: EnigmaDocument, rests: dict[int, Note]
) -> EnigmaDocument:
    if not rests:
        return doc
    entries = []
    for record in doc.entries.records:
        if field_int(record.attrs.get("entnum")) in rests:
            fields = dict(record.fields)
            fields.pop("note")
            fields["numNotes"] = "0"
            record = replace(record, fields=fields)
        entries.append(record)
    return EnigmaDocument(
        version=doc.version,
        header=doc.header,
        mappings=doc.mappings,
        options=doc.options,
        others=doc.others,
        details=doc.details,
        entries=EntriesPool(tuple(entries)),
        texts=doc.texts,
    )


def _postprocess_event_notes(
    entnum: int,
    key_raw: int,
    notes: List[etree._Element],
    records: Dict[int, Record],
    rests: dict[int, Note],
    transposition: StaffTransposition,
    entry_sizes: Dict[int, int],
) -> None:
    entry_rec = records[entnum]
    if _record_flag(entry_rec, "ignore"):
        for note_el in notes:
            note_el.set("print-object", "no")
    if entnum in entry_sizes:
        for note_el in notes:
            _apply_entry_size(note_el, entry_sizes[entnum])
    if _record_flag(entry_rec, "upStem"):
        for note_el in notes:
            _insert_note_stem(note_el, "up")
    elif _record_flag(entry_rec, "downStem"):
        for note_el in notes:
            _insert_note_stem(note_el, "down")
    if entnum in rests:
        position = spell_note(rests[entnum], decode_key(key_raw), transposition).written
        rest = notes[0].find("rest")
        etree.SubElement(rest, "display-step").text = position.letter
        etree.SubElement(rest, "display-octave").text = str(position.octave)
    else:
        raw_notes = _note_records_for_entry(entry_rec)
        parsed_notes = read_entry(entry_rec).notes
        if len(notes) > 1:
            for note_el, source in zip(notes, parsed_notes, strict=True):
                _restore_note_ties(note_el, source)
        for idx, note_el in enumerate(notes):
            note_rec = raw_notes[idx] if idx < len(raw_notes) else None
            if note_rec is not None and _record_flag(note_rec, "showAcci"):
                alter_text = note_el.findtext("pitch/alter")
                alter = int(alter_text) if alter_text is not None else 0
                _insert_accidental(note_el, alter, note_rec)


def _measure_cursor_divs(meas_el: etree._Element) -> int:
    cursor = 0
    for child in meas_el:
        if child.tag == "note" and child.find("chord") is None:
            cursor += field_int(child.findtext("duration")) or 0
        elif child.tag == "forward":
            cursor += field_int(child.findtext("duration")) or 0
        elif child.tag == "backup":
            cursor -= field_int(child.findtext("duration")) or 0
    return max(0, cursor)


def _splice_voice2_segments(
    tree: etree._ElementTree,
    doc: EnigmaDocument,
    v2_doc: EnigmaDocument,
    v2_segments: List[object],
    records: Dict[int, Record],
    rests: dict[int, Note],
    transpositions: Dict[str, StaffTransposition],
    entry_sizes: Dict[int, int],
    locations: Dict[int, Tuple[EntryLocation, ...]],
    slash_flagged_grace: bool,
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]],
    note_order: int,
) -> int:
    v2_xml = to_musicxml(build_score(_sanitize_positioned_rests_for_export(v2_doc, rests)))
    v2_tree = etree.parse(BytesIO(v2_xml), etree.XMLParser(resolve_entities=False, no_network=True))

    part_map = {p.attrib["id"]: p for p in tree.findall("part")}
    v2_part_map = {p.attrib["id"]: p for p in v2_tree.findall("part")}

    for seg in v2_segments:
        pid = f"P{seg.staff}"
        v1_part = part_map.get(pid)
        v2_part = v2_part_map.get(pid)
        if v1_part is None or v2_part is None:
            continue
        v1_meas = v1_part.find(f"measure[@number='{seg.measure}']")
        v2_meas = v2_part.find(f"measure[@number='{seg.synthetic_measure}']")
        if v1_meas is None or v2_meas is None:
            continue

        v1_div_el = v1_part.find("measure/attributes/divisions")
        v1_divs = field_int(v1_div_el.text) if v1_div_el is not None else 1
        v1_divs = v1_divs or 1
        v2_divs = field_int(v2_part.findtext("measure/attributes/divisions")) or 1
        start_denom = Fraction(seg.start_edu, EDU_PER_QUARTER).denominator if seg.start_edu > 0 else 1
        unified = math.lcm(v1_divs, v2_divs, start_denom)

        if unified > v1_divs and v1_div_el is not None:
            factor1 = unified // v1_divs
            v1_div_el.text = str(unified)
            for d_el in v1_part.findall(".//duration"):
                if d_el.text:
                    d_el.text = str(int(d_el.text) * factor1)
            v1_divs = unified

        factor2 = unified // v2_divs
        if factor2 > 1:
            for d_el in v2_meas.findall(".//duration"):
                if d_el.text:
                    d_el.text = str(int(d_el.text) * factor2)

        v2_events: List[List[etree._Element]] = []
        for note in v2_meas.findall("note"):
            if note.find("chord") is None:
                v2_events.append([])
            v2_events[-1].append(note)

        seg_entries: List[Tuple[int, EntryLocation]] = []
        for entnum in seg.entnums:
            loc = next(
                (l for l in locations.get(entnum, ()) if l.staff == seg.staff and l.measure == seg.measure),
                None,
            )
            if loc is not None:
                seg_entries.append((entnum, loc))

        if len(seg_entries) != len(v2_events):
            continue

        _recompute_grace_and_principal_beams(
            seg_entries, v2_events, records, rests, slash_flagged_grace
        )
        transposition = transpositions.get(pid, StaffTransposition(0, 0))

        used_voices = {
            field_int(n.findtext("voice"))
            for n in v1_meas.findall("note")
            if field_int(n.findtext("voice")) is not None
        }
        v2_voice = next((v for v in range(2, 9) if v not in used_voices), 2)

        right_barline = None
        for child in list(v1_meas):
            if child.tag == "barline" and child.get("location") == "right":
                right_barline = child
                v1_meas.remove(child)

        cursor = _measure_cursor_divs(v1_meas)
        if cursor > 0:
            backup = etree.SubElement(v1_meas, "backup")
            etree.SubElement(backup, "duration").text = str(cursor)
        if seg.start_edu > 0:
            fwd_dur = int(round(seg.start_edu * v1_divs / EDU_PER_QUARTER))
            if fwd_dur > 0:
                fwd = etree.SubElement(v1_meas, "forward")
                etree.SubElement(fwd, "duration").text = str(fwd_dur)

        for (entnum, loc), notes in zip(seg_entries, v2_events, strict=True):
            note_order += 1
            note_by_part_entry[(pid, entnum)] = (note_order, notes[0])
            _postprocess_event_notes(
                entnum, loc.key_signature, notes, records, rests, transposition, entry_sizes
            )
            for note_el in notes:
                v_el = note_el.find("voice")
                if v_el is not None:
                    v_el.text = str(v2_voice)
                v1_meas.append(note_el)

        if right_barline is not None:
            v1_meas.append(right_barline)

    return note_order


def _export_musicxml(doc: EnigmaDocument) -> bytes:
    rests = _positioned_rests(doc)
    records = {int(record.attrs["entnum"]): record for record in doc.entries.of_tag("entry")}
    grace_opts = doc.options.get("graceNoteOptions")
    slash_flagged_grace = grace_opts is not None and _record_flag(grace_opts, "slashFlaggedGraceNotes")
    entry_sizes = {
        entnum: _record_int(rec, "percent", 100)
        for rec in doc.details.of_tag("entrySize")
        if _is_score_record(rec)
        for entnum in [field_int(rec.attrs.get("entnum"))]
        if entnum is not None
    }
    safe_doc, composite_timesigs, key_wrap_overrides = prepare_export_safety(doc)
    v1_doc, v2_doc, v2_segments = split_voice2_document(safe_doc)
    export_doc = _sanitize_positioned_rests_for_export(v1_doc, rests)
    xml = to_musicxml(build_score(export_doc))
    transpositions = {
        f"P{record.attrs['cmper']}": read_transposition(record)
        for record in safe_doc.others.of_tag("staffSpec") if _is_score_record(record)
    }
    v1_locations = locate_entries(v1_doc)
    sources: dict[tuple[str, str, str], list[tuple[int, EntryLocation]]] = defaultdict(list)
    for entnum in entry_chain(v1_doc).order:
        for location in v1_locations.get(entnum, ()):
            sources[(f"P{location.staff}", str(location.measure), str(location.layer))].append((entnum, location))

    tree = etree.parse(BytesIO(xml), etree.XMLParser(resolve_entities=False, no_network=True))
    note_by_part_entry: Dict[Tuple[str, int], Tuple[int, etree._Element]] = {}
    note_order = 0
    for part in tree.findall("part"):
        part_id = part.attrib["id"]
        transposition = transpositions.get(part_id, StaffTransposition(interval=0, adjust=0))
        for index, measure in enumerate(part.findall("measure")):
            if transposition.adjust:
                key = measure.find("attributes/key/fifths")
                if key is not None:
                    key.text = str(int(key.text) + transposition.adjust)
            if index == 0 and not transposition.is_concert and doc.version != "mus":
                _append_transpose(measure.find("attributes"), transposition)

            groups: dict[str, list[list[etree._Element]]] = defaultdict(list)
            for note in measure.findall("note"):
                voice = groups[note.findtext("voice")]
                if note.find("chord") is None:
                    voice.append([])
                voice[-1].append(note)
            for layer, events in groups.items():
                entries = sources.get((part_id, measure.attrib["number"], layer), ())
                if not entries:
                    continue
                _recompute_grace_and_principal_beams(
                    entries, events, records, rests, slash_flagged_grace
                )
                for (entnum, location), notes in zip(entries, events, strict=True):
                    note_order += 1
                    note_by_part_entry[(part_id, entnum)] = (note_order, notes[0])
                    _postprocess_event_notes(
                        entnum, location.key_signature, notes, records, rests, transposition, entry_sizes
                    )

    all_locations = locate_entries(doc)
    if v2_doc is not None and v2_segments:
        note_order = _splice_voice2_segments(
            tree,
            doc,
            v2_doc,
            v2_segments,
            records,
            rests,
            transpositions,
            entry_sizes,
            all_locations,
            slash_flagged_grace,
            note_by_part_entry,
            note_order,
        )

    enhance_musicxml_tree(
        tree,
        doc,
        all_locations,
        _entry_beat_offsets(doc),
        note_by_part_entry,
        composite_timesigs=composite_timesigs,
        key_wrap_overrides=key_wrap_overrides,
    )
    etree.indent(tree, space="  ")
    return etree.tostring(tree, encoding="UTF-8", xml_declaration=True) + b"\n"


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
        manifest = extract_manifest_from_document(
            doc,
            musx_path.name,
            preset=preset,
            initial_warnings=norm_warnings,
        )
        _write_compressed_mxl(_export_musicxml(doc), mxl_out)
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

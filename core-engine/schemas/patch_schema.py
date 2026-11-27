from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field

EVPU_PER_INCH = 288.0
EVPU_PER_MM = EVPU_PER_INCH / 25.4
EVPU_PER_SPACE = 24.0
EFIX_PER_EVPU = 64.0
EFIX_PER_SPACE = EVPU_PER_SPACE * EFIX_PER_EVPU
EVPU16THS_PER_EVPU = 16.0
STANDARD_STAFF_SPACES = 4.0
EDU_PER_QUARTER = 1024.0


def evpu_to_mm(evpu: float) -> float:
    return round(evpu / EVPU_PER_MM, 4)


def evpu_to_spaces(evpu: float, staff_scale_pct: float = 100.0) -> float:
    scale_factor = staff_scale_pct / 100.0 if staff_scale_pct > 0 else 1.0
    return round((evpu / EVPU_PER_SPACE) / scale_factor, 4)


class PresetMode(str, Enum):
    STRICT = "strict"
    HYBRID = "hybrid"


class BreakType(str, Enum):
    NONE = "none"
    SYSTEM = "system"
    PAGE = "page"


class ObjectCategory(str, Enum):
    DYNAMIC = "dynamic"
    TECHNIQUE_TEXT = "technique_text"
    EXPRESSION_TEXT = "expression_text"
    HAIRPIN = "hairpin"
    SLUR = "slur"
    CUSTOM_LINE = "custom_line"
    TUPLET_BRACKET = "tuplet_bracket"
    REHEARSAL_MARK = "rehearsal_mark"


class PageGeometry(BaseModel):
    page_width_mm: float = Field(default=210.0)
    page_height_mm: float = Field(default=297.0)
    staff_size_mm: float = Field(default=7.0)
    top_margin_spaces: float = Field(default=6.0)
    bottom_margin_spaces: float = Field(default=6.0)
    left_margin_spaces: float = Field(default=5.0)
    right_margin_spaces: float = Field(default=5.0)
    right_page_left_margin_spaces: Optional[float] = None
    right_page_right_margin_spaces: Optional[float] = None
    first_system_indent_mm: Optional[float] = None
    subsequent_system_indent_mm: Optional[float] = None
    spaces_between_staves: Optional[float] = None
    spaces_between_systems: Optional[float] = None


class MeasureBreakPatch(BaseModel):
    measure_number: int = Field(..., ge=1)
    break_type: BreakType = BreakType.NONE
    lock_system: bool = False


class ObjectOverridePatch(BaseModel):
    measure_number: int = Field(..., ge=1)
    staff_index: int = Field(..., ge=1)
    voice_index: int = Field(default=1, ge=1, le=4)
    beat_position: float = Field(..., ge=0.0)
    end_measure_number: Optional[int] = Field(default=None, ge=1)
    end_beat_position: Optional[float] = Field(default=None, ge=0.0)
    category: ObjectCategory
    text_match: Optional[str] = None
    dx_spaces: float = 0.0
    dy_spaces: float = 0.0
    rh_dx_spaces: float = 0.0
    rh_dy_spaces: float = 0.0
    is_custom_override: bool = False


class PatchManifest(BaseModel):
    schema_version: str = "1.0.0"
    source_filename: str
    preset_mode: PresetMode = PresetMode.HYBRID
    page_geometry: PageGeometry = Field(default_factory=PageGeometry)
    measure_breaks: List[MeasureBreakPatch] = Field(default_factory=list)
    object_overrides: List[ObjectOverridePatch] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)

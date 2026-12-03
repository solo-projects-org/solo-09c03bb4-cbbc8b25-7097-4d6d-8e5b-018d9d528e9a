"""Input parsing and validation for imported / manually reported counts.

Rules (from the task):
- 报数 (broken count) must be an integer in [0, 100]; anything else is an
  invalid supplementary report and is rejected without touching stored records.
- Dates are normalized to ISO ``YYYY-MM-DD``.
- Side labels are normalized to ``test`` / ``control`` from Chinese/English
  aliases.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any, Optional

BROKEN_MIN = 0
BROKEN_MAX = 100

_SIDE_TEST = {
    "试验", "实验", "试验侧", "实验组", "试验组", "换参数", "换参", "参数组",
    "test", "t", "treatment", "trt", "exp", "experiment", "experimental",
    "changed", "param", "parameter",
}
_SIDE_CONTROL = {
    "对照", "对照组", "对照侧", "对照组侧", "基线", "基准", "control", "c",
    "ctrl", "baseline", "check", "standard",
}

_PAIR_HEADERS = {
    "产线对", "产线配对", "配对", "线对", "pair", "paircode", "pair_code",
    "pairid", "pair_id", "linepair", "line_pair", "配对编号", "产线对编号",
}
_DATE_HEADERS = {
    "日期", "报数日期", "抽检日期", "试验日期", "date", "report_date",
    "reportdate", "day", "sampling_date", "sample_date",
}
_SIDE_HEADERS = {
    "侧", "试验或对照侧", "组别", "分组", "实验侧", "试验/对照", "side",
    "group", "arm", "role", "test_control", "test_or_control",
}
_BROKEN_HEADERS = {
    "破袋件数", "破袋数", "破袋数量", "破袋", "破袋个数", "破损件数",
    "broken", "broken_count", "brokencount", "bags_broken", "break_count",
    "breaks", "count", "broken_bags",
}


class ValidationError(ValueError):
    """Raised when a single report field is invalid.

    ``field`` names the offending column/form field; ``message`` is a
    user-facing Chinese explanation.
    """

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


def normalize_pair_code(raw: Any) -> str:
    if raw is None:
        raise ValidationError("pair_code", "产线对不能为空")
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    text = re.sub(r"\s+", "", text)
    if not text:
        raise ValidationError("pair_code", "产线对不能为空")
    return text.upper() if text.isascii() else text


def parse_report_date(raw: Any) -> str:
    """Parse a date into ``YYYY-MM-DD``, accepting -, /, . separators."""
    if raw is None:
        raise ValidationError("report_date", "日期不能为空")
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    if not text:
        raise ValidationError("report_date", "日期不能为空")
    m = re.fullmatch(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?", text)
    if not m:
        # Also accept a bare YYYYMMDD.
        m2 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
        if not m2:
            raise ValidationError(
                "report_date", f"日期格式无法识别：{raw!r}，应为 YYYY-MM-DD（如 2026-11-01）"
            )
        y, mo, d = (int(x) for x in m2.groups())
    else:
        y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        raise ValidationError("report_date", f"日期不存在：{raw!r}") from None


def normalize_side(raw: Any) -> str:
    if raw is None:
        raise ValidationError("side", "试验/对照侧不能为空")
    text = unicodedata.normalize("NFKC", str(raw)).strip().lower()
    text = re.sub(r"[\s_\-：:（）()]+", "", text)
    if text in _SIDE_TEST:
        return "test"
    if text in _SIDE_CONTROL:
        return "control"
    # Chinese labels without punctuation after removing spaces etc.
    if "试验" in text or "实验" in text:
        return "test"
    if "对照" in text or "基线" in text:
        return "control"
    raise ValidationError(
        "side", f"侧别无法识别：{raw!r}，请填写“试验”或“对照”（test/control）"
    )


_INT_RE = re.compile(r"^\d+$")


def parse_broken(raw: Any) -> int:
    """Validate a broken-count value: integer in [0, 100]."""
    if isinstance(raw, bool):
        raise ValidationError("broken", "破袋件数必须是 0 到 100 的整数")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            raise ValidationError("broken", f"破袋件数必须是整数，收到 {raw}")
        value = int(raw)
    else:
        text = unicodedata.normalize("NFKC", str(raw)).strip()
        if not text:
            raise ValidationError("broken", "破袋件数不能为空")
        if not _INT_RE.fullmatch(text):
            raise ValidationError(
                "broken", f"破袋件数必须是 0 到 100 的整数，收到 {raw!r}"
            )
        value = int(text)
    if not (BROKEN_MIN <= value <= BROKEN_MAX):
        raise ValidationError(
            "broken", f"破袋件数须为 {BROKEN_MIN} 到 {BROKEN_MAX} 的整数，收到 {value}"
        )
    return value


def normalize_header(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name)).strip().lower()
    return re.sub(r"[\s_\-（）()]+", "", text)


def map_header(name: str) -> Optional[str]:
    """Map a raw CSV header to one of the four canonical fields."""
    key = normalize_header(name)
    if key in {normalize_header(h) for h in _PAIR_HEADERS}:
        return "pair_code"
    if key in {normalize_header(h) for h in _DATE_HEADERS}:
        return "report_date"
    if key in {normalize_header(h) for h in _SIDE_HEADERS}:
        return "side"
    if key in {normalize_header(h) for h in _BROKEN_HEADERS}:
        return "broken"
    return None

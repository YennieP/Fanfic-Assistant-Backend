"""评分模型输出的解析与引文核对（EVAL-007 方案 §5.1 第 5 条、§6.4）。

- JSON 根本无法解析，或没有 items 列表：整次失败（evaluation_result_invalid）。
- JSON 完整、个别条目不合规：逐项降级。漏答的记为“模型没有给出”，清单外的编号丢弃。
- 引文按宽松规范化（NFKC、统一引号与省略号、合并空白）匹配原文，只用于匹配，
  不改显示内容；返回原文中的 [start, end)，按码点计算。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

from .prompt import (
    ITEM_STATUSES,
    MAX_QUOTES,
    MAX_UNCERTAINTIES,
    RED_LINE_STATUSES,
)

MAX_NOTE_CHARS = 200


class JudgeOutputInvalid(ValueError):
    """评分输出整体无法使用。异常信息不含模型输出内容。"""


@dataclass
class Answer:
    status: str
    quotes: list[str] = field(default_factory=list)
    note: str = ''


@dataclass
class ParsedJudgeOutput:
    answers: dict[str, Answer]
    invalid: set[str]
    unknown_ids: int
    duplicate_ids: int
    uncertainties: list[dict]


def _load_json(text) -> object:
    if not isinstance(text, str) or not text.strip():
        raise JudgeOutputInvalid('empty judge output')
    clean = re.sub(r'```(?:json)?\s*|\s*```', '', text).strip()
    candidates = [clean]
    start, end = clean.find('{'), clean.rfind('}')
    if 0 <= start < end:
        candidates.append(clean[start:end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise JudgeOutputInvalid('judge output is not JSON')


def parse_judge_output(text, expected: dict[str, str]) -> ParsedJudgeOutput:
    """expected：交给模型的编号 → 是否红线（'red_lines' 或其他分项代码）。"""
    data = _load_json(text)
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise JudgeOutputInvalid('judge output has no items list')

    answers: dict[str, Answer] = {}
    invalid: set[str] = set()
    seen: set[str] = set()
    unknown_ids = duplicate_ids = 0
    for raw in data['items']:
        if not isinstance(raw, dict):
            continue
        rid = raw.get('id')
        if not isinstance(rid, str) or rid.strip() not in expected:
            unknown_ids += 1
            continue
        rid = rid.strip()
        if rid in seen:
            duplicate_ids += 1
            continue
        seen.add(rid)

        allowed = RED_LINE_STATUSES if expected[rid] == 'red_lines' else ITEM_STATUSES
        status = raw.get('status')
        if not isinstance(status, str) or status.strip() not in allowed:
            invalid.add(rid)
            continue
        raw_quotes = raw.get('quotes')
        quotes = (
            [quote for quote in raw_quotes if isinstance(quote, str) and quote.strip()]
            if isinstance(raw_quotes, list) else []
        )[:MAX_QUOTES]
        note = raw.get('note')
        note = note.strip()[:MAX_NOTE_CHARS] if isinstance(note, str) else ''
        answers[rid] = Answer(status=status.strip(), quotes=quotes, note=note)

    uncertainties = []
    raw_uncertainties = data.get('uncertainties')
    if isinstance(raw_uncertainties, list):
        for raw in raw_uncertainties:
            if len(uncertainties) >= MAX_UNCERTAINTIES:
                break
            if not isinstance(raw, dict):
                continue
            rid = raw.get('id')
            note = raw.get('note')
            rid = rid.strip() if isinstance(rid, str) else ''
            if rid and rid not in expected:
                continue
            if not isinstance(note, str) or not note.strip():
                continue
            uncertainties.append({'rid': rid, 'note': note.strip()[:MAX_NOTE_CHARS]})

    return ParsedJudgeOutput(
        answers=answers,
        invalid=invalid,
        unknown_ids=unknown_ids,
        duplicate_ids=duplicate_ids,
        uncertainties=uncertainties,
    )


# ── 引文核对 ──────────────────────────────────────────────────────────────

_EQUIVALENTS = {
    '“': '"', '”': '"', '„': '"', '‟': '"', '「': '"', '」': '"', '『': '"', '』': '"',
    '‘': '"', '’': '"', '‚': '"', '‛': '"', "'": '"', '″': '"', '′': '"',
    '⋯': '...',
}


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """宽松规范化，并记录每个规范化字符来自原文的哪个码点。"""
    out: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        for piece in unicodedata.normalize('NFKC', char):
            for c in _EQUIVALENTS.get(piece, piece):
                if c.isspace():
                    if not out or out[-1] == ' ':
                        continue
                    c = ' '
                elif c == '.' and len(out) >= 3 and out[-3:] == ['.', '.', '.']:
                    continue  # 省略号：“……”与“...”等价
                out.append(c)
                origin.append(index)
    return ''.join(out), origin


def locate_quote(text: str, quote: str) -> tuple[int, int] | None:
    """在原文里找引文，返回 [start, end)（码点）；找不到返回 None。"""
    normalized_quote = _normalize_with_map(quote)[0].strip()
    if not normalized_quote:
        return None
    normalized_text, origin = _normalize_with_map(text)
    position = normalized_text.find(normalized_quote)
    if position < 0:
        return None
    return origin[position], origin[position + len(normalized_quote) - 1] + 1


def verify_quotes(text: str, quotes: list[str]) -> list[dict]:
    result = []
    for quote in quotes:
        span = locate_quote(text, quote)
        result.append({
            'text': quote,
            'verified': span is not None,
            'start': span[0] if span else None,
            'end': span[1] if span else None,
        })
    return result

"""逐条结果 → 分项、红线、篇幅、总分（EVAL-007 方案 §6.2、§6.3，决定 D1–D3）。

口径（未经验证的产品约定，只用于产品内展示）：
- 分项只计“符合 / 偏离 / 未完成”三种状态的条目，k 为计分条目数，n 为该分项的全部条目数；
  偏离、未完成须有核实过的引文才计分。分项分 = 10 × 符合 / k，四舍五入为整数。
- 总分（D1）：角色言行占一半，关系、场景、情节中已评的几项平分另一半；
  只有角色言行已评时总分等于它。四舍五入保留一位小数。角色言行未评时没有总分。
- 红线封顶：有“违反”且引文核实过的红线时，总分不超过 3；引文未核实为“可能违反”，不封顶。
- 篇幅：程序计数（中文数非空白字符、英文数单词，口径同前端 countOutput），
  档位边界放宽 20% 判定，不计入总分。
"""

from __future__ import annotations

import re
from fractions import Fraction

from generation.requirements import (
    DIM_CHARACTER,
    DIM_LENGTH,
    DIM_PLOT,
    DIM_RED_LINES,
    DIM_RELATIONSHIP,
    DIM_SCENE,
    SOURCE_SCENE,
)

from .judging import ParsedJudgeOutput, verify_quotes
from .plan import (
    REASON_INJECTION_UNCONFIRMED,
    REASON_NO_SCENE,
    REASON_NOT_INJECTED,
    EvaluationPlan,
)

SCORED_DIMENSIONS = (DIM_CHARACTER, DIM_RELATIONSHIP, DIM_SCENE, DIM_PLOT)
RED_LINE_CAP = 3
LENGTH_TOLERANCE = Fraction(1, 5)
LENGTH_TIERS = {'short': (None, 300), 'medium': (300, 800), 'long': (800, None)}

_NOT_APPLICABLE_REASON = {
    DIM_CHARACTER: 'no_card_items',
    DIM_RELATIONSHIP: 'no_relationship',
    DIM_SCENE: 'no_scene_fields',
    DIM_PLOT: 'no_scene_fields',
}
_DIMENSION_LABELS = {
    DIM_CHARACTER: '角色言行',
    DIM_RELATIONSHIP: '关系互动',
    DIM_SCENE: '场景落实',
    DIM_PLOT: '情节目标',
}


# 生成时有、评估时这一分项的条目全被删光：是“已删除，未评估”，不是“不适用”（方案 §5.2）。
REASON_DELETED_AFTER_GENERATION = 'deleted_after_generation'
_REASONING_TEXT_LIMIT = 40


def _deleted_in(plan: EvaluationPlan, dimension: str) -> bool:
    return any(entry.get('dimension') == dimension for entry in plan.deleted)


def _round_half_up(value: Fraction, digits: int = 0) -> Fraction:
    scale = 10 ** digits
    return Fraction(int(value * scale * 2 + 1) // 2, scale)


def count_output(text: str, language: str) -> int:
    if language == 'en':
        return len([word for word in re.split(r'\s+', text) if word])
    return len(re.sub(r'\s+', '', text))


def length_check(plan: EvaluationPlan, text: str) -> dict:
    if DIM_LENGTH in plan.unavailable:
        return {'status': 'not_evaluated', 'reason': plan.unavailable[DIM_LENGTH]}
    requirement = plan.requirements.first(SOURCE_SCENE, 'desired_length')
    if requirement is None:
        return {'status': 'not_applicable', 'reason': 'no_length_tier'}
    if not plan.language_known:
        return {'status': 'not_evaluated', 'reason': 'no_language', 'rid': requirement.rid}
    tier = requirement.values['value']
    lower, upper = LENGTH_TIERS[tier]
    count = count_output(text, plan.output_language)
    low_ok = lower is None or count >= lower * (1 - LENGTH_TOLERANCE)
    high_ok = upper is None or count <= upper * (1 + LENGTH_TOLERANCE)
    result = 'within' if low_ok and high_ok else ('too_short' if not low_ok else 'too_long')
    return {
        'status': 'evaluated',
        'rid': requirement.rid,
        'tier': tier,
        'unit': 'words' if plan.output_language == 'en' else 'chars',
        'count': count,
        'lower': lower,
        'upper': upper,
        'tolerance': float(LENGTH_TOLERANCE),
        'result': result,
    }


def _item_entry(planned, answer, invalid: bool, text: str) -> dict:
    requirement = planned.requirement
    entry = {
        'rid': requirement.rid,
        'dimension': requirement.dimension,
        'source': requirement.source,
        'field': requirement.field,
        'text': requirement.text,
        # 这条要求实际读取的取值，前端按界面语言自己写标签（UX-012）；text 仍是中文模板
        'values': requirement.values,
        'injected': requirement.injected,
        'status': None,
        'quotes': [],
        'note': '',
        'counted': False,
        'reason': planned.reason,
    }
    if not planned.judge:
        return entry
    if answer is None:
        entry['reason'] = 'invalid_answer' if invalid else 'no_answer'
        return entry
    entry['status'] = answer.status
    entry['note'] = answer.note
    if answer.status in ('deviated', 'missing', 'violated'):
        entry['quotes'] = verify_quotes(text, answer.quotes)
    return entry


def _has_verified_quote(entry: dict) -> bool:
    return any(quote['verified'] for quote in entry['quotes'])


def score_evaluation(plan: EvaluationPlan, parsed: ParsedJudgeOutput, text: str) -> dict:
    item_results, red_lines = [], []
    for planned in plan.items:
        if planned.requirement.dimension == DIM_LENGTH:
            continue
        rid = planned.requirement.rid
        entry = _item_entry(planned, parsed.answers.get(rid), rid in parsed.invalid, text)
        if planned.requirement.dimension == DIM_RED_LINES:
            verdict = None
            if entry['status'] == 'violated':
                verdict = 'violated' if _has_verified_quote(entry) else 'possible_violation'
            elif entry['status'] in ('not_violated', 'unclear'):
                verdict = entry['status']
            entry['verdict'] = verdict
            red_lines.append(entry)
            continue
        if planned.scorable and entry['status'] == 'met':
            entry['counted'] = True
        elif planned.scorable and entry['status'] in ('deviated', 'missing'):
            if _has_verified_quote(entry):
                entry['counted'] = True
            else:
                entry['reason'] = 'quote_unverified'
        item_results.append(entry)

    dimensions = [_dimension_result(dim, plan, item_results) for dim in SCORED_DIMENSIONS]
    dimensions.append(_red_line_dimension(plan, red_lines))

    scores = {d['dimension']: d['score'] for d in dimensions if d.get('score') is not None}
    violated = [entry['rid'] for entry in red_lines if entry['verdict'] == 'violated']

    total = uncapped = None
    components = []
    if DIM_CHARACTER in scores:
        others = [scores[dim] for dim in (DIM_RELATIONSHIP, DIM_SCENE, DIM_PLOT) if dim in scores]
        if others:
            raw = Fraction(scores[DIM_CHARACTER], 2) + Fraction(sum(others), 2 * len(others))
            components = [{'dimension': DIM_CHARACTER, 'weight': 0.5, 'score': scores[DIM_CHARACTER]}] + [
                {'dimension': dim, 'weight': round(0.5 / len(others), 4), 'score': scores[dim]}
                for dim in (DIM_RELATIONSHIP, DIM_SCENE, DIM_PLOT) if dim in scores
            ]
        else:
            raw = Fraction(scores[DIM_CHARACTER])
            components = [{'dimension': DIM_CHARACTER, 'weight': 1.0, 'score': scores[DIM_CHARACTER]}]
        uncapped = float(_round_half_up(raw, 1))
        total = min(uncapped, float(RED_LINE_CAP)) if violated else uncapped

    judged_uninjected = [
        entry for entry in item_results + red_lines
        if entry['reason'] in (REASON_NOT_INJECTED, REASON_INJECTION_UNCONFIRMED)
        and entry['status'] is not None
    ]
    basis = {
        'components': components,
        'dimensions': [
            {'dimension': d['dimension'], 'k': d['k'], 'n': d['n']} for d in dimensions
        ],
        # 有核实过的违反就按封顶规则处理；uncapped_total 保留封顶前的分数
        'capped': bool(violated) and total is not None,
        'capped_by': violated if total is not None else [],
        'cap': RED_LINE_CAP,
        'uncapped_total': uncapped,
        'not_injected': {
            'n': len(judged_uninjected),
            'm': len([e for e in judged_uninjected if e['status'] in ('deviated', 'missing', 'violated')]),
        },
        'rounding': 'half_up',
        'unknown_ids': parsed.unknown_ids,
        'duplicate_ids': parsed.duplicate_ids,
    }

    uncertainties = [
        {'rid': entry['rid'], 'kind': 'possible_violation', 'note': entry['note']}
        for entry in red_lines if entry['verdict'] == 'possible_violation'
    ] + [
        {'rid': item['rid'], 'kind': 'model', 'note': item['note']}
        for item in parsed.uncertainties
    ]

    return {
        'item_results': item_results,
        'red_lines': red_lines,
        'dimensions': dimensions,
        'length_check': length_check(plan, text),
        'total_score': total,
        'basis': basis,
        'uncertainties': uncertainties,
        'character_score': scores.get(DIM_CHARACTER),
    }


def _dimension_result(dimension: str, plan: EvaluationPlan, item_results: list[dict]) -> dict:
    entries = [entry for entry in item_results if entry['dimension'] == dimension]
    n = len(entries)
    counted = [entry for entry in entries if entry['counted']]
    k = len(counted)
    counts = {
        status: len([e for e in entries if e['status'] == status])
        for status in ('met', 'deviated', 'missing', 'not_triggered', 'unclear')
    }
    counts['no_answer'] = len([e for e in entries if e['reason'] in ('no_answer', 'invalid_answer')])
    result = {'dimension': dimension, 'k': k, 'n': n, 'counts': counts, 'score': None}
    if dimension in plan.unavailable:
        result.update(status='not_evaluated', reason=plan.unavailable[dimension])
    elif n == 0 and _deleted_in(plan, dimension):
        result.update(status='not_evaluated', reason=REASON_DELETED_AFTER_GENERATION)
    elif n == 0:
        result.update(status='not_applicable', reason=_NOT_APPLICABLE_REASON[dimension])
    elif k == 0:
        # 全部条目同一个原因（例如 AU 已删除）时写明原因，否则统称“没有可计分的条目”
        reasons = {entry['reason'] for entry in entries}
        shared = next(iter(reasons)) if len(reasons) == 1 else ''
        result.update(status='not_evaluated', reason=shared or 'nothing_scorable')
    else:
        met = len([e for e in counted if e['status'] == 'met'])
        result.update(status='scored', score=int(_round_half_up(Fraction(10 * met, k))))
    return result


def _red_line_dimension(plan: EvaluationPlan, red_lines: list[dict]) -> dict:
    n = len(red_lines)
    judged = [entry for entry in red_lines if entry['verdict'] is not None]
    counts = {
        verdict: len([e for e in red_lines if e['verdict'] == verdict])
        for verdict in ('violated', 'possible_violation', 'not_violated', 'unclear')
    }
    result = {'dimension': DIM_RED_LINES, 'k': len(judged), 'n': n, 'counts': counts, 'score': None}
    if n == 0:
        if plan.unavailable.get(DIM_SCENE) == REASON_NO_SCENE:
            result.update(status='not_evaluated', reason=REASON_NO_SCENE)
        elif _deleted_in(plan, DIM_RED_LINES):
            result.update(status='not_evaluated', reason=REASON_DELETED_AFTER_GENERATION)
        else:
            result.update(status='not_applicable', reason='no_red_lines')
    elif not judged:
        result.update(status='not_evaluated', reason='nothing_scorable')
    else:
        result.update(status='evaluated')
    return result


def _describe(entry: dict) -> str:
    """旧前端只显示 reasoning：除编号外写出条目文字（过长截断）和模型给的理由。"""
    text = ' '.join((entry.get('text') or '').split())
    if len(text) > _REASONING_TEXT_LIMIT:
        text = text[:_REASONING_TEXT_LIMIT] + '…'
    described = f"{entry['rid']}「{text}」" if text else entry['rid']
    note = ' '.join((entry.get('note') or '').split())
    return f'{described}（{note}）' if note else described


def compose_reasoning(result: dict) -> str:
    """judge_reasoning 由服务端按分项结论拼接（旧前端过渡期显示用）。"""
    parts = []
    by_rid_status: dict[str, list[str]] = {}
    for entry in result['item_results']:
        if entry['counted'] and entry['status'] in ('deviated', 'missing'):
            by_rid_status.setdefault(f"{entry['dimension']}:{entry['status']}", []).append(_describe(entry))
    for dimension in result['dimensions']:
        name = dimension['dimension']
        if name == DIM_RED_LINES:
            continue
        label = _DIMENSION_LABELS[name]
        if dimension['status'] == 'scored':
            text = f"{label} {dimension['score']} 分（基于 {dimension['k']}/{dimension['n']} 条）"
            deviated = by_rid_status.get(f'{name}:deviated')
            missing = by_rid_status.get(f'{name}:missing')
            if deviated:
                text += f"，偏离 {'、'.join(deviated)}"
            if missing:
                text += f"，未完成 {'、'.join(missing)}"
            parts.append(text)
        elif dimension['status'] == 'not_evaluated':
            parts.append(f'{label}未评估')
    violated = [_describe(e) for e in result['red_lines'] if e['verdict'] == 'violated']
    possible = [_describe(e) for e in result['red_lines'] if e['verdict'] == 'possible_violation']
    if violated:
        parts.append(f"违反红线 {'、'.join(violated)}")
    if possible:
        parts.append(f"可能违反红线 {'、'.join(possible)}（引文未核实）")
    if result['total_score'] is not None:
        prefix = f"总分 {result['total_score']}"
        if result['basis']['capped']:
            prefix += f"（因红线 {'、'.join(result['basis']['capped_by'])} 封顶）"
        parts.insert(0, prefix)
    return '；'.join(parts) or '没有可计分的条目'

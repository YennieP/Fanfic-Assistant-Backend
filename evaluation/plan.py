"""评估依据：核对回执、选择路径，并把当前资料与生成时的要求清单逐条比对。

对应 EVAL-007 方案 §4.2（有回执）、§4.3（旧路径）和 §5.2（回退表）。本模块只决定
“哪些条目交给评分模型、哪些计分、哪些因为什么原因不评”，不调用模型、不写库。
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field

from django.core import signing
from django.core.exceptions import ValidationError

from characters.effective_context import (
    build_effective_character_context,
    build_effective_character_context_in_order,
)
from characters.models import AUMod, BaseCard, RelationshipMembership
from generation.receipts import RECEIPT_VERSION, load_receipt, text_fingerprint
from generation.requirements import (
    DIM_CHARACTER,
    DIM_LENGTH,
    DIM_PLOT,
    DIM_RED_LINES,
    DIM_RELATIONSHIP,
    DIM_SCENE,
    DIM_SYSTEM,
    SOURCE_SCENE,
    SOURCE_SYSTEM,
    Requirement,
    RequirementList,
    build_requirement_list,
)

# legacy_path 取值（与 ConsistencyScore.LEGACY_PATH_CHOICES 一致）
VERIFIED = 'none'
NO_RECEIPT = 'no_receipt'
ISSUE_FAILED = 'issue_failed'
UNKNOWN_VERSION = 'unknown_version'

# 条目不送评或不计分的原因（前端按代码渲染文案）
REASON_NOT_INJECTED = 'not_injected'
REASON_INJECTION_UNCONFIRMED = 'injection_unconfirmed'
REASON_CHANGED = 'changed_after_generation'
REASON_ADDED = 'added_after_generation'
REASON_AU_DELETED = 'au_deleted'
REASON_RULES_CHANGED = 'compare_version_changed'
REASON_NO_LANGUAGE = 'no_language'
REASON_PLATFORM_CONFLICT = 'platform_conflict'
REASON_NO_SCENE = 'no_scene'
REASON_PROGRAM_CHECK = 'program_check'

_FIRST_OR_SECOND_PERSON = (
    '第一人称', '第二人称', '一人称', '二人称',
    'first person', 'first-person', 'second person', 'second-person',
)


class EvaluationRejected(Exception):
    """整次评估不进行；view 转成 ``{code, detail}``。"""

    def __init__(self, code: str, detail: str, status: int):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.status = status


@dataclass
class PlannedItem:
    requirement: Requirement
    judge: bool
    scorable: bool
    reason: str = ''


@dataclass
class EvaluationPlan:
    legacy_path: str
    character: BaseCard
    au_mod: AUMod | None
    requirements: RequirementList
    items: list[PlannedItem]
    relationship_ids: list[str]
    output_language: str
    language_known: bool
    scene: dict | None
    generation_provider: str | None
    generation_model: str | None
    deleted: list[dict] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)
    warnings: list[dict] = field(default_factory=list)

    @property
    def verified(self) -> bool:
        return self.legacy_path == VERIFIED


def parse_generation_id(raw) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise EvaluationRejected(
            'invalid_generation_id', 'generation_id 格式不正确', 400,
        ) from None


# ── 回执 ──────────────────────────────────────────────────────────────────

def _valid_v1_payload(payload: dict) -> bool:
    fingerprint = payload.get('req_fp')
    return (
        isinstance(payload.get('gid'), str)
        and isinstance(payload.get('cid'), str)
        and (payload.get('au') is None or isinstance(payload.get('au'), str))
        and isinstance(payload.get('rels'), list)
        and all(isinstance(rel, str) for rel in payload['rels'])
        and isinstance(payload.get('scene'), dict)
        and payload.get('lang') in ('zh', 'en')
        and isinstance(payload.get('prov'), str)
        and isinstance(payload.get('model'), str)
        and isinstance(payload.get('req_v'), int)
        and isinstance(fingerprint, list)
        and all(
            isinstance(pair, list) and len(pair) == 2
            and all(isinstance(part, str) for part in pair)
            for pair in fingerprint
        )
        and isinstance(payload.get('text_fp'), str)
    )


def read_receipt(data, generation_id: uuid.UUID, generated_text: str) -> tuple[str, dict | None]:
    """返回 (legacy_path, 已验签的 v1 载荷)。回执不可信时抛 EvaluationRejected。"""
    if 'receipt' not in data:
        return NO_RECEIPT, None
    token = data.get('receipt')
    if token is None:
        return ISSUE_FAILED, None
    if not isinstance(token, str) or not token:
        raise EvaluationRejected('receipt_invalid', '生成回执无效，请重新生成', 400)
    try:
        payload = load_receipt(token)
    except signing.BadSignature:
        raise EvaluationRejected('receipt_invalid', '生成回执无效或已过期，请重新生成', 400) from None
    if payload.get('v') != RECEIPT_VERSION:
        return UNKNOWN_VERSION, None
    if not _valid_v1_payload(payload):
        raise EvaluationRejected('receipt_invalid', '生成回执无效，请重新生成', 400)
    if payload['gid'] != str(generation_id):
        raise EvaluationRejected('receipt_mismatch', '生成回执与本次评估的生成记录不符', 409)
    if payload['text_fp'] != text_fingerprint(generated_text):
        raise EvaluationRejected('receipt_mismatch', '正文与生成时不一致，请重新生成', 409)
    return VERIFIED, payload


# ── 比对 ──────────────────────────────────────────────────────────────────

def _key_parts(key: str) -> tuple[str, str]:
    parts = key.split('|')
    return parts[0], parts[1] if len(parts) > 1 else ''


_SCENE_DIMENSIONS = {
    'location': DIM_SCENE, 'characters': DIM_SCENE, 'secondary_characters': DIM_SCENE,
    'time': DIM_SCENE, 'tone': DIM_SCENE, 'perspective': DIM_SCENE,
    'scene_role': DIM_PLOT, 'target_state': DIM_PLOT, 'intent': DIM_PLOT,
    'desired_length': DIM_LENGTH, 'scene_restrictions': DIM_RED_LINES,
}


def dimension_of(source: str, field_name: str) -> str:
    if field_name == 'forbidden_behaviors':
        return DIM_RED_LINES
    if source == SOURCE_SCENE:
        return _SCENE_DIMENSIONS.get(field_name, DIM_SCENE)
    if source == SOURCE_SYSTEM:
        return DIM_SYSTEM
    if source.startswith('relationship:'):
        return DIM_RELATIONSHIP
    return DIM_CHARACTER


def _rules_bound(source: str) -> bool:
    """比对版本变化时不可比的来源：角色卡、AU、关系。"""
    return source not in (SOURCE_SCENE, SOURCE_SYSTEM)


def _pattern_keys(keys) -> list[str]:
    return [key for key in keys if key.startswith('card|behavioral_patterns|')]


def compare_with_receipt(current: RequirementList, payload: dict):
    """返回 (逐条状态 dict: 条目序号 → 原因或 ''，已删除条目列表)。

    有稳定 ID 的按 ID 匹配；没有 ID 的按“来源 + 字段 + 内容哈希”作多重集合匹配。
    不按位置比较，只调整顺序不算改动。
    """
    fingerprint = [tuple(pair) for pair in payload['req_fp']]
    rules_changed = payload['req_v'] != current.compare_version
    remaining = Counter(fingerprint)
    receipt_id_keys = Counter(key for key, _ in fingerprint if '|id:' in key)

    states: dict[int, str] = {}
    for index, item in enumerate(current.items):
        if rules_changed and _rules_bound(item.source):
            states[index] = REASON_RULES_CHANGED
            continue
        pair = (item.key, item.content_hash)
        id_keyed = '|id:' in item.key
        if remaining[pair] > 0:
            remaining[pair] -= 1
            if id_keyed:
                receipt_id_keys[item.key] -= 1
            states[index] = ''
        elif id_keyed and receipt_id_keys[item.key] > 0:
            # 同一 ID、内容变了：生成后改过
            receipt_id_keys[item.key] -= 1
            stale = next(p for p in remaining if p[0] == item.key and remaining[p] > 0)
            remaining[stale] -= 1
            states[index] = REASON_CHANGED
        else:
            states[index] = REASON_ADDED

    deleted = []
    for (key, _), count in remaining.items():
        source, field_name = _key_parts(key)
        if rules_changed and _rules_bound(source):
            continue
        for _ in range(count):
            deleted.append({
                'source': source,
                'field': field_name,
                'dimension': dimension_of(source, field_name),
            })

    receipt_patterns = _pattern_keys(key for key, _ in fingerprint)
    current_patterns = _pattern_keys(item.key for item in current.items)
    patterns_reordered = receipt_patterns != current_patterns
    return states, deleted, patterns_reordered


def _perspective_conflicts(scene: dict | None) -> bool:
    perspective = (scene or {}).get('perspective')
    if not isinstance(perspective, str):
        return False
    lowered = perspective.casefold()
    return any(marker in lowered for marker in _FIRST_OR_SECOND_PERSON)


def _plan_items(
    requirements: RequirementList,
    *,
    states: dict[int, str] | None,
    patterns_reordered: bool,
    au_deleted: bool,
    language_known: bool,
    conflict: bool,
) -> list[PlannedItem]:
    planned = []
    for index, item in enumerate(requirements.items):
        reason = states.get(index, '') if states is not None else ''
        if reason:
            planned.append(PlannedItem(item, judge=False, scorable=False, reason=reason))
            continue
        if item.dimension == DIM_LENGTH:
            # 篇幅由程序计数，不交给模型
            planned.append(PlannedItem(item, judge=False, scorable=False, reason=REASON_PROGRAM_CHECK))
            continue
        if au_deleted and item.dimension == DIM_CHARACTER:
            planned.append(PlannedItem(item, judge=False, scorable=False, reason=REASON_AU_DELETED))
            continue
        if item.source == SOURCE_SYSTEM and item.field == 'output_language' and not language_known:
            planned.append(PlannedItem(item, judge=False, scorable=False, reason=REASON_NO_LANGUAGE))
            continue
        if conflict and (
            (item.source == SOURCE_SYSTEM and item.field == 'narration')
            or (item.source == SOURCE_SCENE and item.field == 'perspective')
        ):
            planned.append(PlannedItem(item, judge=False, scorable=False, reason=REASON_PLATFORM_CONFLICT))
            continue
        if not item.injected:
            planned.append(PlannedItem(item, judge=True, scorable=False, reason=REASON_NOT_INJECTED))
            continue
        if patterns_reordered and item.field == 'behavioral_patterns':
            planned.append(PlannedItem(
                item, judge=True, scorable=False, reason=REASON_INJECTION_UNCONFIRMED,
            ))
            continue
        planned.append(PlannedItem(item, judge=True, scorable=True))
    return planned


# ── 两条路径 ──────────────────────────────────────────────────────────────

def _character(user, character_id) -> BaseCard:
    try:
        return BaseCard.objects.get(id=character_id, owner=user)
    except (BaseCard.DoesNotExist, ValidationError, ValueError, TypeError):
        raise EvaluationRejected('character_not_found', '角色不存在', 404) from None


def _au_by_id(user, au_mod_id) -> AUMod | None:
    try:
        return AUMod.objects.filter(id=au_mod_id, character__owner=user).first()
    except (ValidationError, ValueError, TypeError):
        return None


def build_verified_plan(user, payload: dict, requested_au_mod_id) -> EvaluationPlan:
    character = _character(user, payload['cid'])
    warnings: list[dict] = []

    au_mod = None
    au_deleted = False
    if payload['au']:
        candidate = _au_by_id(user, payload['au'])
        if candidate is not None and candidate.character_id == character.id:
            au_mod = candidate
        else:
            au_deleted = True
            warnings.append({'code': 'au_deleted'})
    elif requested_au_mod_id:
        # 作者选了 AU，但生成时没有用上（AU 不属于该角色或已不存在）
        warnings.append({'code': 'au_not_used'})

    context = build_effective_character_context_in_order(character, au_mod, payload['rels'])
    present = set(context.active_relationship_ids)
    missing_relationships = [rel for rel in payload['rels'] if rel not in present]
    if missing_relationships:
        warnings.append({'code': 'relationship_deleted', 'ids': missing_relationships})

    requirements = build_requirement_list(
        character, au_mod, context, payload['scene'], payload['lang'],
    )
    states, deleted, patterns_reordered = compare_with_receipt(requirements, payload)
    if payload['req_v'] != requirements.compare_version:
        warnings.append({'code': 'compare_version_changed'})

    conflict = _perspective_conflicts(payload['scene'])
    items = _plan_items(
        requirements,
        states=states,
        patterns_reordered=patterns_reordered,
        au_deleted=au_deleted,
        language_known=True,
        conflict=conflict,
    )
    _append_item_warnings(warnings, items, deleted, conflict)
    return EvaluationPlan(
        legacy_path=VERIFIED,
        character=character,
        au_mod=au_mod,
        requirements=requirements,
        items=items,
        relationship_ids=list(payload['rels']),
        output_language=payload['lang'],
        language_known=True,
        scene=payload['scene'],
        generation_provider=payload['prov'] or None,
        generation_model=payload['model'] or None,
        deleted=deleted,
        warnings=warnings,
    )


def build_legacy_plan(user, legacy_path: str, data, generation_log) -> EvaluationPlan:
    """旧路径：沿用请求里的字段，按“未校验”评估（方案 §4.3）。"""
    character = _character(user, data.get('character_id'))
    warnings: list[dict] = [{'code': 'unverified', 'legacy_path': legacy_path}]

    au_mod = None
    au_deleted = False
    au_mod_id = data.get('au_mod_id')
    if au_mod_id:
        candidate = _au_by_id(user, au_mod_id)
        if candidate is None:
            au_deleted = True
            warnings.append({'code': 'au_deleted'})
        elif candidate.character_id != character.id:
            # 生成端同样会跳过它：这次生成本来就没用 AU
            warnings.append({'code': 'au_not_of_character'})
        else:
            au_mod = candidate

    active_ids = data.get('active_relationship_ids') or []
    resolved_ids = (
        data.get('resolved_relationship_ids') or []
        if 'resolved_relationship_ids' in data
        else None
    )
    context = build_effective_character_context(character, au_mod, active_ids, resolved_ids)

    raw_scene = data.get('scene_input')
    scene = raw_scene if isinstance(raw_scene, dict) else None
    raw_language = data.get('output_language')
    language_known = raw_language in ('zh', 'en')
    output_language = raw_language if language_known else 'zh'

    requirements = build_requirement_list(
        character, au_mod, context, scene or {}, output_language,
    )
    conflict = _perspective_conflicts(scene)
    items = _plan_items(
        requirements,
        states=None,
        patterns_reordered=False,
        au_deleted=au_deleted,
        language_known=language_known,
        conflict=conflict,
    )
    unavailable = {}
    if scene is None:
        unavailable = {
            DIM_SCENE: REASON_NO_SCENE,
            DIM_PLOT: REASON_NO_SCENE,
            DIM_LENGTH: REASON_NO_SCENE,
        }
        warnings.append({'code': 'no_scene'})
    if not language_known:
        warnings.append({'code': 'no_language'})
    _append_item_warnings(warnings, items, [], conflict)
    return EvaluationPlan(
        legacy_path=legacy_path,
        character=character,
        au_mod=au_mod,
        requirements=requirements,
        items=items,
        relationship_ids=list(context.active_relationship_ids),
        output_language=output_language,
        language_known=language_known,
        scene=scene,
        generation_provider=None,
        generation_model=(generation_log.model or None) if generation_log else None,
        unavailable=unavailable,
        warnings=warnings,
    )


def _append_item_warnings(warnings, items, deleted, conflict) -> None:
    changed = [p.requirement.rid for p in items if p.reason in (REASON_CHANGED, REASON_ADDED)]
    if changed:
        warnings.append({'code': 'requirements_changed', 'count': len(changed), 'rids': changed})
    if deleted:
        warnings.append({'code': 'requirements_deleted', 'count': len(deleted), 'items': deleted})
    if conflict:
        warnings.append({'code': 'platform_conflict'})


def relationship_participants(user, relationship_ids) -> list[dict]:
    """关系参与者姓名，只作识别用的上下文，不是要求、不进哈希。"""
    if not relationship_ids:
        return []
    memberships = (
        RelationshipMembership.objects
        .filter(relationship_id__in=relationship_ids, relationship__owner=user)
        .select_related('character')
        .order_by('created_at')
    )
    names: dict[str, list[str]] = {str(rel): [] for rel in relationship_ids}
    for membership in memberships:
        names.setdefault(str(membership.relationship_id), []).append(membership.character.name)
    return [{'id': str(rel), 'participants': names.get(str(rel), [])} for rel in relationship_ids]

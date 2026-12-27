"""生成端与评分端共用的“要求清单”（EVAL-007 方案 §3）。

输入为角色卡、实际用到的 AU、有效上下文（已按 inherit_exclude 排除、按优先级排好的关系）、
场景与输出语言，输出带编号的要求清单。每条要求记录：

- ``key``：用来跨时间匹配同一条要求。有稳定 ID 的用 ID，没有的用“来源 + 字段 + 内容哈希”；
- ``rid``：本次清单里的短编号（如 ``P3``、``F1``），给评分模型和作者反馈用；
- ``source``：``card`` / ``au`` / ``relationship:<id>`` / ``scene`` / ``system``；
- ``dimension``：所属分项；
- ``values``：这条要求实际读取的取值，哈希只对它计算；
- ``injected``：生成时是否注入了提示词（例如第 6 条以后的行为模式不注入）。

生成提示词由这份清单渲染（``generation/prompt.py``），所以“读哪些字段、截断到第几条”
只在这里决定一次。角色名、作品名、AU 名、关系参与者姓名只是识别用的上下文，不是要求，
也不进哈希：作者改名不会让条目被判为“改过”。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Iterable

from characters.effective_context import (
    EffectiveCharacterContext,
    EffectiveListItem,
    _normalize_items,
)
from characters.models import AUMod, BaseCard

# 比对版本：只在“读取哪些字段”或“截断规则”改变时升（方案 §3.3）。回执里记录它。
REQUIREMENTS_COMPARE_VERSION = 1
# 渲染版本：只改 ``text`` 的措辞时升，不影响比对。
REQUIREMENTS_RENDER_VERSION = 1

# 生成提示词注入的行为模式条数上限（第 6 条起列为“平台未注入”）。
BEHAVIORAL_PATTERN_INJECT_LIMIT = 5

DIM_CHARACTER = 'character'
DIM_RELATIONSHIP = 'relationship'
DIM_SCENE = 'scene'
DIM_PLOT = 'plot'
DIM_RED_LINES = 'red_lines'
DIM_LENGTH = 'length'
DIM_SYSTEM = 'system'

_RID_PREFIX = {
    DIM_CHARACTER: 'P',
    DIM_RELATIONSHIP: 'R',
    DIM_SCENE: 'S',
    DIM_PLOT: 'G',
    DIM_RED_LINES: 'F',
    DIM_LENGTH: 'L',
    DIM_SYSTEM: 'Y',
}

SOURCE_CARD = 'card'
SOURCE_AU = 'au'
SOURCE_SCENE = 'scene'
SOURCE_SYSTEM = 'system'

LENGTH_TIERS = ('short', 'medium', 'long')


def relationship_source(relationship_id: str) -> str:
    return f'relationship:{relationship_id}'


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def content_hash(values: dict) -> str:
    return hashlib.sha256(canonical_json(values).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Requirement:
    key: str
    rid: str
    source: str
    field: str
    dimension: str
    values: dict
    content_hash: str
    injected: bool
    item_id: str = ''
    text: str = ''

    def as_dict(self) -> dict:
        """落库与回执用的普通 dict（键名稳定，不依赖 camelCase 渲染）。"""
        return {
            'key': self.key,
            'rid': self.rid,
            'source': self.source,
            'field': self.field,
            'dimension': self.dimension,
            'text': self.text,
            'hash': self.content_hash,
            'injected': self.injected,
        }


@dataclass(frozen=True)
class RequirementList:
    items: tuple[Requirement, ...]
    output_language: str
    compare_version: int = REQUIREMENTS_COMPARE_VERSION
    render_version: int = REQUIREMENTS_RENDER_VERSION
    # 识别用的上下文，不是要求
    relationship_order: tuple[str, ...] = field(default_factory=tuple)

    def select(self, source: str, field_name: str) -> list[Requirement]:
        return [
            item for item in self.items
            if item.source == source and item.field == field_name
        ]

    def first(self, source: str, field_name: str) -> Requirement | None:
        selected = self.select(source, field_name)
        return selected[0] if selected else None

    def fields_from(self, sources: Iterable[str], field_name: str) -> list[Requirement]:
        wanted = set(sources)
        return [
            item for item in self.items
            if item.source in wanted and item.field == field_name
        ]

    def fingerprint(self) -> list[list[str]]:
        """回执用的“条目键 → 内容哈希”，用有序对列表表示（没有 ID 的条目可能重复）。"""
        return [[item.key, item.content_hash] for item in self.items]


class _Builder:
    def __init__(self):
        self._items: list[tuple] = []

    def add(
        self,
        *,
        source: str,
        field_name: str,
        dimension: str,
        values: dict,
        injected: bool = True,
        item_id: str = '',
        text: str = '',
    ) -> None:
        self._items.append((source, field_name, dimension, values, injected, item_id, text))

    def build(self, output_language: str, relationship_order: tuple[str, ...]) -> RequirementList:
        counters: dict[str, int] = {}
        items = []
        for source, field_name, dimension, values, injected, item_id, text in self._items:
            digest = content_hash(values)
            if item_id:
                key = f'{source}|{field_name}|id:{item_id}'
            else:
                key = f'{source}|{field_name}|h:{digest}'
            prefix = _RID_PREFIX[dimension]
            counters[prefix] = counters.get(prefix, 0) + 1
            items.append(Requirement(
                key=key,
                rid=f'{prefix}{counters[prefix]}',
                source=source,
                field=field_name,
                dimension=dimension,
                values=values,
                content_hash=digest,
                injected=injected,
                item_id=item_id,
                text=text,
            ))
        return RequirementList(
            items=tuple(items),
            output_language=output_language,
            relationship_order=relationship_order,
        )


def character_pronoun(character: BaseCard) -> str:
    if character.gender and character.gender != 'other':
        return character.gender
    if character.gender == 'other':
        return character.gender_pronoun or ''
    return ''


def _effective_source(item: EffectiveListItem, au_items: set[tuple[str, str]]) -> str:
    return SOURCE_AU if (item.id, item.content) in au_items else SOURCE_CARD


def _au_item_keys(au_mod: AUMod | None, field_name: str) -> set[tuple[str, str]]:
    """AU 自己的条目（与有效上下文同一套归一化）。有效条目与之相同即来自 AU。"""
    if au_mod is None:
        return set()
    return {(item.id, item.content) for item in _normalize_items(getattr(au_mod, field_name))}


def _raw_id(entry) -> str:
    if isinstance(entry, dict) and isinstance(entry.get('id'), str):
        return entry['id'].strip()
    return ''


def _well_formed_pattern(pattern) -> bool:
    return (
        isinstance(pattern, dict)
        and isinstance(pattern.get('trigger', {}), dict)
        and isinstance(pattern.get('response', {}), dict)
    )


def build_requirement_list(
    character: BaseCard,
    au_mod: AUMod | None,
    effective_context: EffectiveCharacterContext,
    scene_input: dict,
    output_language: str = 'zh',
) -> RequirementList:
    """按生成提示词实际读取的字段产出要求清单。顺序与生成提示词的出现顺序一致。"""
    b = _Builder()

    # ── 系统层要求 ──────────────────────────────────────────────────────
    b.add(
        source=SOURCE_SYSTEM, field_name='output_language', dimension=DIM_SYSTEM,
        values={'lang': 'en' if output_language == 'en' else 'zh'},
        text='全文使用英文' if output_language == 'en' else '全文使用简体中文',
    )
    b.add(
        source=SOURCE_SYSTEM, field_name='narration', dimension=DIM_SYSTEM,
        values={'person': 'third'},
        text='用第三人称叙述',
    )
    pronoun = character_pronoun(character)
    if pronoun:
        b.add(
            source=SOURCE_SYSTEM, field_name='pronoun', dimension=DIM_SYSTEM,
            values={
                'pronoun': pronoun,
                'gender': character.gender,
                'gender_type': character.gender_type if character.gender == 'other' else '',
            },
            text=f'全文统一用「{pronoun}」称呼该角色',
        )

    # ── 角色卡与 AU：角色言行（①） ─────────────────────────────────────
    if character.mbti:
        values = {'mbti': character.mbti}
        text = f'MBTI：{character.mbti}'
        if character.mbti_notes:
            values['notes'] = character.mbti_notes
            text += f'（{character.mbti_notes}）'
        b.add(source=SOURCE_CARD, field_name='mbti', dimension=DIM_CHARACTER,
              values=values, text=text)

    au_label_keys = _au_item_keys(au_mod, 'quick_labels')
    for item in effective_context.quick_labels:
        b.add(
            source=_effective_source(item, au_label_keys), field_name='quick_labels',
            dimension=DIM_CHARACTER, values={'content': item.content},
            item_id=item.id, text=f'性格标签：{item.content}',
        )

    for entry in character.core_values or []:
        b.add(source=SOURCE_CARD, field_name='core_values', dimension=DIM_CHARACTER,
              values={'content': entry['content']}, item_id=_raw_id(entry),
              text=f'核心价值观：{entry["content"]}')
    for entry in character.core_fears or []:
        b.add(source=SOURCE_CARD, field_name='core_fears', dimension=DIM_CHARACTER,
              values={'content': entry['content']}, item_id=_raw_id(entry),
              text=f'核心恐惧：{entry["content"]}')
    for entry in character.key_experiences or []:
        b.add(source=SOURCE_CARD, field_name='key_experiences', dimension=DIM_CHARACTER,
              values={'content': entry['content']}, item_id=_raw_id(entry),
              text=f'形成性经历：{entry["content"]}')

    for index, pattern in enumerate(character.behavioral_patterns or []):
        injected = index < BEHAVIORAL_PATTERN_INJECT_LIMIT
        if not injected and not _well_formed_pattern(pattern):
            # 生成提示词从不读取第 6 条以后的行为模式；格式异常时只跳过，不能让清单比旧提示词更容易出错。
            continue
        trigger = pattern.get('trigger', {})
        response = pattern.get('response', {})
        t = trigger.get('immediate', '')
        r_now = response.get('immediate', '')
        r_int = response.get('internal', '')
        if not (t and r_now):
            continue
        values = {'trigger': t, 'response': r_now}
        text = f'行为模式：触发“{t}”时，当下“{r_now}”'
        if r_int:
            values['internal'] = r_int
            text += f'，内心“{r_int}”'
        b.add(
            source=SOURCE_CARD, field_name='behavioral_patterns', dimension=DIM_CHARACTER,
            values=values, item_id=_raw_id(pattern), injected=injected, text=text,
        )

    au_forbidden_keys = _au_item_keys(au_mod, 'forbidden_behaviors')
    for item in effective_context.forbidden_behaviors:
        b.add(
            source=_effective_source(item, au_forbidden_keys), field_name='forbidden_behaviors',
            dimension=DIM_RED_LINES, values={'content': item.content},
            item_id=item.id, text=f'人设红线：{item.content}',
        )

    if character.default_state:
        b.add(source=SOURCE_CARD, field_name='default_state', dimension=DIM_CHARACTER,
              values={'content': character.default_state},
              text=f'日常基调：{character.default_state}')
    if character.emotion_expression_style:
        b.add(source=SOURCE_CARD, field_name='emotion_expression_style',
              dimension=DIM_CHARACTER, values={'content': character.emotion_expression_style},
              text=f'情绪表达：{character.emotion_expression_style}')

    speech_tags = character.speech_style_custom_tags or {}
    scene_tags = speech_tags.get('sceneType') or speech_tags.get('scene_type') or []
    target_tags = speech_tags.get('targetType') or speech_tags.get('target_type') or []
    if scene_tags:
        b.add(source=SOURCE_CARD, field_name='speech_scene_tags', dimension=DIM_CHARACTER,
              values={'tags': list(scene_tags)},
              text=f'场景类型惯用台词风格：{"、".join(scene_tags)}')
    if target_tags:
        b.add(source=SOURCE_CARD, field_name='speech_target_tags', dimension=DIM_CHARACTER,
              values={'tags': list(target_tags)},
              text=f'对象类型惯用台词风格：{"、".join(target_tags)}')

    if au_mod:
        for field_name, label in (
            ('setting', '世界观'),
            ('role_title', '身份'),
            ('role_age', '年龄'),
            ('role_current_situation', '当前处境'),
        ):
            value = getattr(au_mod, field_name)
            if value:
                b.add(source=SOURCE_AU, field_name=field_name, dimension=DIM_CHARACTER,
                      values={'content': value}, text=f'AU {label}：{value}')

    # ── 关系（③ 与 ⑥） ────────────────────────────────────────────────
    relationship_order = []
    for relationship in effective_context.relationships:
        source = relationship_source(relationship.id)
        relationship_order.append(relationship.id)
        if relationship.overall_tone:
            b.add(source=source, field_name='overall_tone', dimension=DIM_RELATIONSHIP,
                  values={'content': relationship.overall_tone},
                  text=f'关系基调：{relationship.overall_tone}')
        for item in relationship.quick_labels:
            b.add(source=source, field_name='quick_labels', dimension=DIM_RELATIONSHIP,
                  values={'content': item.content}, item_id=item.id,
                  text=f'在此关系中的性格切面：{item.content}')
        for item in relationship.forbidden_behaviors:
            b.add(source=source, field_name='forbidden_behaviors', dimension=DIM_RED_LINES,
                  values={'content': item.content}, item_id=item.id,
                  text=f'关系专属红线：{item.content}')
        for calls, names in relationship.nicknames_for_others:
            b.add(source=source, field_name='nicknames_for_others',
                  dimension=DIM_RELATIONSHIP,
                  values={'calls': calls, 'as': list(names)},
                  text=f'称呼 {calls} 为：{"、".join(names)}')

    # ── 场景（④ ⑤ ⑥ ⑦） ──────────────────────────────────────────────
    _add_scene_requirements(b, scene_input or {})

    return b.build(
        'en' if output_language == 'en' else 'zh',
        tuple(relationship_order),
    )


def build_scene_requirement_list(scene_input: dict, output_language: str = 'zh') -> RequirementList:
    """只含场景条目的清单（不依赖角色卡），供只渲染用户提示词的调用方使用。"""
    b = _Builder()
    _add_scene_requirements(b, scene_input or {})
    return b.build('en' if output_language == 'en' else 'zh', ())


_SCENE_LIST_FIELDS = ('characters', 'secondary_characters')

# 要求清单读取的全部场景字段（回执按它规范化场景，评估时据此重建同一份清单）。
SCENE_FIELDS = (
    'location', 'characters', 'secondary_characters', 'time', 'tone', 'perspective',
    'scene_role', 'target_state', 'desired_length', 'intent', 'scene_restrictions',
)

_SCENE_TEXT_LABELS = {
    'location': '地点',
    'characters': '主要在场角色',
    'secondary_characters': '次要/背景角色',
    'time': '时间',
    'tone': '基调',
    'perspective': '叙述视角',
    'scene_role': '场景作用',
    'target_state': '目标状态',
    'intent': '写作意图',
}


def _add_scene_requirements(b: _Builder, scene_input: dict) -> None:
    def add(field_name: str, dimension: str, value) -> None:
        # 只有在场/背景角色是名单，与生成提示词一样拼接；其余字段原样写入，
        # 客户端传了数组等非字符串值也不报错（与旧提示词一致）。
        if field_name in _SCENE_LIST_FIELDS:
            text_value = ', '.join(value)
        else:
            text_value = value
        b.add(source=SOURCE_SCENE, field_name=field_name, dimension=dimension,
              values={'value': value},
              text=f'{_SCENE_TEXT_LABELS[field_name]}：{text_value}')

    if scene_input.get('location'):
        add('location', DIM_SCENE, scene_input['location'])
    chars = scene_input.get('characters', [])
    if chars:
        add('characters', DIM_SCENE, list(chars))
    secondary = scene_input.get('secondary_characters', [])
    if secondary:
        add('secondary_characters', DIM_SCENE, list(secondary))
    for field_name in ('time', 'tone', 'perspective'):
        if scene_input.get(field_name):
            add(field_name, DIM_SCENE, scene_input[field_name])
    for field_name in ('scene_role', 'target_state'):
        if scene_input.get(field_name):
            add(field_name, DIM_PLOT, scene_input[field_name])
    tier = scene_input.get('desired_length')
    if tier and tier in LENGTH_TIERS:
        b.add(source=SOURCE_SCENE, field_name='desired_length', dimension=DIM_LENGTH,
              values={'value': tier}, text=f'篇幅档位：{tier}')
    if scene_input.get('intent'):
        add('intent', DIM_PLOT, scene_input['intent'])
    if scene_input.get('scene_restrictions'):
        restrictions = scene_input['scene_restrictions']
        b.add(source=SOURCE_SCENE, field_name='scene_restrictions', dimension=DIM_RED_LINES,
              values={'value': restrictions}, text=f'本场景禁止出现：{restrictions}')

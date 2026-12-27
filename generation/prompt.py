"""生成提示词。

提示词由 ``generation.requirements`` 的要求清单渲染：读哪些字段、截断到第几条只在清单里决定，
评分端拿到的是同一份清单（EVAL-007 §3）。角色名、作品名、AU 名只用于识别，不是要求，
仍从角色卡/AU 直接读取。改动本文件的输出必须同时更新快照测试 tests/test_generation_prompt_snapshot.py。
"""

from characters.effective_context import (
    EffectiveCharacterContext,
    compose_effective_character_context,
)
from characters.models import BaseCard, AUMod

from .requirements import (
    SOURCE_AU,
    SOURCE_CARD,
    SOURCE_SCENE,
    SOURCE_SYSTEM,
    RequirementList,
    build_requirement_list,
    build_scene_requirement_list,
    relationship_source,
)


def build_prompt(
    character: BaseCard,
    au_mod: AUMod | None,
    scene_input: dict,
    style_fragments: list | None = None,
    output_language: str = 'zh',
    effective_context: EffectiveCharacterContext | None = None,
) -> tuple[str, str]:
    """
    返回 (system_prompt, user_prompt)

    output_language: 生成文本的目标语言（'zh' = 简体中文，'en' = English）
      默认 'zh'，向后兼容。
      前端写作页「输出语言」下拉传入，优先于 LLM 自行判断（实测不注入时会输出繁体中文）。

    effective_context 由 characters.effective_context 统一解析；为空时仅合成
    BaseCard 与 AU Mod，方便不经过 API view 的调用方保持兼容。
    """
    system, user, _ = build_prompt_with_requirements(
        character, au_mod, scene_input, style_fragments,
        output_language=output_language,
        effective_context=effective_context,
    )
    return system, user


def build_prompt_with_requirements(
    character: BaseCard,
    au_mod: AUMod | None,
    scene_input: dict,
    style_fragments: list | None = None,
    output_language: str = 'zh',
    effective_context: EffectiveCharacterContext | None = None,
) -> tuple[str, str, RequirementList]:
    """返回 (system_prompt, user_prompt, 要求清单)；两段提示词都由这份清单渲染。"""
    context = effective_context or compose_effective_character_context(character, au_mod)
    requirements = build_requirement_list(
        character, au_mod, context, scene_input, output_language,
    )
    system = _render_system(character, au_mod, requirements, style_fragments)
    user = _render_user(requirements)
    return system, user, requirements


def _build_user(scene_input: dict, output_language: str = 'zh') -> str:
    """只渲染用户提示词（保留给只关心场景部分的调用方与测试）。"""
    return _render_user(build_scene_requirement_list(scene_input, output_language))


def _contents(items) -> list:
    return [item.values['content'] for item in items]


def _render_system(
    character: BaseCard,
    au_mod: AUMod | None,
    requirements: RequirementList,
    style_fragments: list | None = None,
) -> str:
    output_language = requirements.output_language
    pronoun_req = requirements.first(SOURCE_SYSTEM, 'pronoun')
    pronoun = pronoun_req.values['pronoun'] if pronoun_req else ''

    pronoun_instruction = (
        f'全文统一使用「{pronoun}」称呼{character.name}，不得使用其他人称代词。'
        if pronoun else ''
    )

    # 语言指令：明确注入，避免 LLM 自行判断输出语言（实测不注入时会输出繁体中文）
    # 放在 system prompt 第一行，优先级最高
    if output_language == 'en':
        lang_instruction = 'Write the entire text in English. Do not use any other language.'
        role_intro = f'You are a professional fanfiction writing assistant. Follow the character settings strictly and do not violate character limits.'
        narration_instruction = f'Use third-person narration. Write naturally with emotions matching the character. {pronoun_instruction}Start writing directly without explaining your approach.'
    else:
        lang_instruction = '全文使用简体中文创作，不得使用繁体中文或其他语言。'
        role_intro = '你是一个专业的中文同人文写作助手。严格依照以下角色设定创作，不得违反人设红线。'
        narration_instruction = f'用第三人称叙述，语言自然流畅，情绪表达符合角色特质。{pronoun_instruction}直接开始创作，不解释思路。'

    lines = [
        lang_instruction,
        role_intro,
        narration_instruction,
        '',
        '【角色设定】',
        f'角色名：{character.name}',
    ]

    if pronoun_req:
        gender_type = pronoun_req.values['gender_type']
        if gender_type:
            lines.append(f'性别：{gender_type}（代词：{pronoun}）')
        else:
            lines.append(f'性别代词：{pronoun}')

    if character.fandom:
        lines.append(f'来源：{character.fandom}')
    mbti = requirements.first(SOURCE_CARD, 'mbti')
    if mbti:
        lines.append(f'MBTI：{mbti.values["mbti"]}')
        if 'notes' in mbti.values:
            lines.append(f'MBTI说明：{mbti.values["notes"]}')

    labels = requirements.fields_from((SOURCE_CARD, SOURCE_AU), 'quick_labels')
    if labels:
        lines.append(f'性格标签：{"、".join(_contents(labels))}')

    core_values = requirements.select(SOURCE_CARD, 'core_values')
    if core_values:
        lines.append(f'核心价值观：{"、".join(_contents(core_values))}')
    core_fears = requirements.select(SOURCE_CARD, 'core_fears')
    if core_fears:
        lines.append(f'核心恐惧：{"、".join(_contents(core_fears))}')

    # 形成性经历：决定角色对特定情境的隐性反应
    experiences = requirements.select(SOURCE_CARD, 'key_experiences')
    if experiences:
        lines.append('\n【形成性经历】')
        for item in experiences:
            lines.append(f'  · {item.values["content"]}')

    # 标题只看角色卡是否填过行为模式（与条目是否完整无关），保持既有提示词形态。
    if character.behavioral_patterns:
        lines.append('\n【行为模式】')
        for item in requirements.select(SOURCE_CARD, 'behavioral_patterns'):
            if not item.injected:
                continue
            entry = f'触发：{item.values["trigger"]} → 当下：{item.values["response"]}'
            if 'internal' in item.values:
                entry += f'（内心：{item.values["internal"]}）'
            lines.append(f'  · {entry}')

    forbidden_behaviors = requirements.fields_from((SOURCE_CARD, SOURCE_AU), 'forbidden_behaviors')
    if forbidden_behaviors:
        lines.append('\n【人设红线（绝对不能违反）】')
        for item in forbidden_behaviors:
            lines.append(f'  ✕ {item.values["content"]}')

    default_state = requirements.first(SOURCE_CARD, 'default_state')
    if default_state:
        lines.append(f'\n日常基调：{default_state.values["content"]}')
    emotion = requirements.first(SOURCE_CARD, 'emotion_expression_style')
    if emotion:
        lines.append(f'情绪表达：{emotion.values["content"]}')

    # 台词风格标签：放在情绪表达之后，作为言语层面的补充约束
    scene_tags = requirements.first(SOURCE_CARD, 'speech_scene_tags')
    target_tags = requirements.first(SOURCE_CARD, 'speech_target_tags')
    if scene_tags or target_tags:
        lines.append('\n【台词风格标签】')
        if scene_tags:
            lines.append(f'  场景类型惯用风格：{"、".join(scene_tags.values["tags"])}')
        if target_tags:
            lines.append(f'  对象类型惯用风格：{"、".join(target_tags.values["tags"])}')

    if au_mod:
        lines.append(f'\n【AU设定：{au_mod.au_name}】')
        for field_name, label in (
            ('setting', '世界观'),
            ('role_title', '身份'),
            ('role_age', '年龄'),
            ('role_current_situation', '当前处境'),
        ):
            item = requirements.first(SOURCE_AU, field_name)
            if item:
                lines.append(f'{label}：{item.values["content"]}')

    # 关系实体注入（phase1.md §9）：没有任何条目的关系不产生空标题。
    # 注入位置：AU设定之后、风格示例之前
    visible_relationships = [
        source
        for source in map(relationship_source, requirements.relationship_order)
        if any(item.source == source for item in requirements.items)
    ]
    if visible_relationships:
        lines.append('\n【激活的关系设定】')
        if len(visible_relationships) > 1:
            lines.append(
                '以下关系按优先级从高到低排列；若要求无法同时满足，'
                '优先遵守靠前关系，并保留其余不冲突信息。'
            )
        for priority, source in enumerate(visible_relationships, 1):
            if len(visible_relationships) > 1:
                lines.append(f'\n关系优先级 {priority}：')
            tone = requirements.first(source, 'overall_tone')
            if tone:
                lines.append(f'关系基调：{tone.values["content"]}')

            # 该角色在此关系中的性格切面
            relationship_labels = requirements.select(source, 'quick_labels')
            if relationship_labels:
                label_str = '、'.join(_contents(relationship_labels))
                lines.append(f'{character.name} 在此关系中：{label_str}')

            # 关系专属红线
            relationship_forbidden = requirements.select(source, 'forbidden_behaviors')
            if relationship_forbidden:
                lines.append('关系专属红线：')
                for item in relationship_forbidden:
                    lines.append(f'  ✕ {item.values["content"]}')

            # 称呼规则
            for item in requirements.select(source, 'nicknames_for_others'):
                lines.append(f'称呼 {item.values["calls"]} 为：{"、".join(item.values["as"])}')

    # ── Phase 2：风格示例注入 ────────────────────────────────────────────────
    if style_fragments:
        lines.append('\n【台词风格参考（来自作者历史作品，仅参考语言风格和叙事习惯，不要复制原文）】')
        for i, fragment in enumerate(style_fragments, 1):
            lines.append(f'\n参考片段 {i}：')
            lines.append(fragment.text)
    # ── 注入结束 ────────────────────────────────────────────────────────────

    # 尾部语言指令：LLM 对靠近末尾的指令响应更可靠
    # 用强硬措辞再次强调，防止被大量中文 character card 内容覆盖
    if output_language == 'en':
        lines.append(
            '\n[MANDATORY OUTPUT LANGUAGE INSTRUCTION]\n'
            'You MUST write the ENTIRE response in English ONLY. '
            'The character card above is written in Chinese for reference only. '
            'Your output text must be in English. '
            'Do NOT write any Chinese characters in your response.'
        )
    else:
        lines.append(
            '\n【语言输出指令（强制）】\n'
            '全文必须使用简体中文创作，不得出现繁体字或其他语言。'
        )

    return '\n'.join(lines)


def _render_user(requirements: RequirementList) -> str:
    output_language = requirements.output_language
    if output_language == 'en':
        labels = {
            'intro':      'Please write based on the following scene:',
            'location':   'Location',
            'chars':      'Present characters',
            'secondary':  'Background characters',
            'time':       'Time',
            'tone':       'Tone',
            'perspective':'Perspective',
            'scene_role': 'Scene role',
            'target':     'Target state',
            'length':     'Length',
            'intent':     'Writing intent',
            'restrict':   '[RESTRICTIONS FOR THIS SCENE]',
        }
        # 英文按单词计，与写作台输出栏的英文计数（数单词）一致。
        length_map = {
            'short':  'Short (under 300 words)',
            'medium': 'Medium (300–800 words)',
            'long':   'Long (800+ words)',
        }
    else:
        labels = {
            'intro':      '请根据以下场景信息创作：',
            'location':   '地点',
            'chars':      '主要在场角色',
            'secondary':  '次要/背景角色',
            'time':       '时间',
            'tone':       '基调',
            'perspective':'叙述视角',
            'scene_role': '场景作用',
            'target':     '目标状态',
            'length':     '篇幅',
            'intent':     '写作意图',
            'restrict':   '【本场景禁止出现】',
        }
        length_map = {
            'short':  '短篇（300字以内）',
            'medium': '中篇（300～800字）',
            'long':   '长篇（800字以上）',
        }

    lines = [labels['intro'], '']

    def scene_value(field_name: str):
        item = requirements.first(SOURCE_SCENE, field_name)
        return item.values['value'] if item else None

    if (location := scene_value('location')) is not None:
        lines.append(f'{labels["location"]}：{location}')
    if (chars := scene_value('characters')) is not None:
        lines.append(f'{labels["chars"]}：{", ".join(chars)}')
    if (secondary := scene_value('secondary_characters')) is not None:
        lines.append(f'{labels["secondary"]}：{", ".join(secondary)}')

    for field_name, label_key in (
        ('time', 'time'),
        ('tone', 'tone'),
        ('perspective', 'perspective'),
        ('scene_role', 'scene_role'),
        ('target_state', 'target'),
    ):
        if (value := scene_value(field_name)) is not None:
            lines.append(f'{labels[label_key]}：{value}')
    if (tier := scene_value('desired_length')) is not None:
        lines.append(f'{labels["length"]}：{length_map[tier]}')

    if (intent := scene_value('intent')) is not None:
        lines.append(f'\n{labels["intent"]}：{intent}')

    if (restrictions := scene_value('scene_restrictions')) is not None:
        lines.append(f'\n{labels["restrict"]}\n{restrictions}')

    return '\n'.join(lines)

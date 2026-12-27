"""EVAL-007 第 3a 步：生成提示词改由要求清单渲染后，与旧实现逐字节一致。

旧实现冻结在 tests/legacy_generation_prompt.py。夹具覆盖角色卡各字段、AU、多关系、
称呼、性别分支、超过 5 条的行为模式、不完整的行为模式、空关系、风格片段、未知篇幅档位
和中英两种输出语言。这些夹具不写数据库。
"""

import uuid
from types import SimpleNamespace

import pytest

from characters.effective_context import (
    _RelationshipLayer,
    compose_effective_character_context,
)
from characters.models import AUMod, BaseCard, Relationship, RelationshipMembership
from generation.prompt import _build_user, build_prompt, build_prompt_with_requirements
from tests import legacy_generation_prompt as legacy


def _pattern(trigger, response, internal='', pattern_id=''):
    item = {'trigger': {'immediate': trigger}, 'response': {'immediate': response}}
    if internal:
        item['response']['internal'] = internal
    if pattern_id:
        item['id'] = pattern_id
    return item


def _rich_card(**overrides):
    fields = dict(
        name='沈默',
        fandom='原创世界',
        gender='他',
        mbti='INTJ',
        mbti_notes='外冷内热',
        core_values=[{'id': 'cv1', 'content': '守诺'}, {'content': '护短'}],
        core_fears=[{'id': 'cf1', 'content': '失去同伴'}],
        key_experiences=[{'id': 'ke1', 'content': '少年时被出卖'}, {'content': '独自守城三年'}],
        quick_labels=[
            {'id': 'ql1', 'content': '冷静'},
            {'id': 'ql2', 'content': '嘴硬'},
            {'id': 'ql3', 'content': '记仇'},
        ],
        behavioral_patterns=[
            _pattern('被质疑', '冷笑反问', '其实在意', 'bp1'),
            _pattern('同伴受伤', '立刻挡在前面'),
        ],
        forbidden_behaviors=[
            {'id': 'fb1', 'content': '背叛同伴'},
            {'id': 'fb2', 'content': '当众哭泣'},
        ],
        default_state='疏离但警觉',
        emotion_expression_style='压抑，靠动作泄露',
        speech_style_custom_tags={'sceneType': ['短句', '反问'], 'targetType': ['对长辈客气']},
    )
    fields.update(overrides)
    return BaseCard(**fields)


def _au(**overrides):
    fields = dict(
        au_name='现代校园',
        setting='私立高中',
        role_title='学生会长',
        role_age='17',
        role_current_situation='期末前夕',
        quick_labels=[{'id': 'au-ql1', 'content': '端正'}, {'id': 'ql2', 'content': '嘴硬'}],
        forbidden_behaviors=[{'id': 'au-fb1', 'content': '逃课'}],
        inherit_exclude={'quick_labels': ['ql3'], 'forbidden_behaviors': ['fb2']},
    )
    fields.update(overrides)
    return AUMod(**fields)


def _layer(participants, overall_tone='', **membership_fields):
    relationship = Relationship(id=uuid.uuid4(), overall_tone=overall_tone)
    return _RelationshipLayer(
        relationship=relationship,
        membership=RelationshipMembership(**membership_fields),
        participant_count=participants,
    )


def _relationships():
    return [
        _layer(
            2, '默契但克制',
            quick_labels=[{'id': 'r1-ql', 'content': '会示弱'}],
            forbidden_behaviors=[{'id': 'r1-fb', 'content': '冷战超过一天'}],
            nicknames_for_others=[{'calls': '林照', 'as': ['阿照', '照照']}],
            inherit_exclude={'quick_labels': ['ql1']},
        ),
        # 没有任何条目：不应出现在提示词里，也不改变其余关系的优先级编号
        _layer(3),
        _layer(
            4, '长期并肩',
            quick_labels=[{'id': 'r2-ql', 'content': '保护欲强'}, {'content': '冷静'}],
            nicknames_for_others=[{'calls': '队长', 'as': ['老大']}],
        ),
    ]


FULL_SCENE = {
    'location': '天台',
    'characters': ['沈默', '林照'],
    'secondary_characters': ['路人甲'],
    'time': '傍晚',
    'tone': '压抑',
    'perspective': '第三人称限知',
    'scene_role': '转折',
    'target_state': '两人和解',
    'desired_length': 'medium',
    'intent': '写一场争吵后的沉默',
    'scene_restrictions': '不要出现第三人插话',
}


def _case_rich():
    character = _rich_card()
    au = _au()
    return character, au, compose_effective_character_context(character, au, _relationships())


def _case_many_patterns():
    patterns = [_pattern(f'触发{i}', f'反应{i}', pattern_id=f'p{i}') for i in range(1, 8)]
    patterns.insert(1, {'trigger': {'immediate': '只有触发'}, 'response': {}})
    patterns.append('格式异常的第 9 条')
    character = _rich_card(behavioral_patterns=patterns)
    return character, None, compose_effective_character_context(character, None)


def _case_only_incomplete_patterns():
    character = _rich_card(behavioral_patterns=[{'trigger': {}, 'response': {'immediate': 'x'}}])
    return character, None, compose_effective_character_context(character, None)


def _case_minimal():
    character = BaseCard(name='无名')
    return character, None, compose_effective_character_context(character, None)


def _case_other_gender():
    character = _rich_card(gender='other', gender_type='无性别', gender_pronoun='祂')
    return character, None, compose_effective_character_context(character, None)


def _case_other_gender_without_type():
    character = _rich_card(gender='other', gender_type='', gender_pronoun='ta')
    return character, None, compose_effective_character_context(character, None)


def _case_other_gender_without_pronoun():
    character = _rich_card(gender='other', gender_type='流性', gender_pronoun='')
    return character, None, compose_effective_character_context(character, None)


def _case_snake_case_speech_tags():
    character = _rich_card(
        speech_style_custom_tags={'scene_type': ['长句'], 'target_type': []},
        mbti_notes='',
    )
    return character, None, compose_effective_character_context(character, None)


def _case_empty_au():
    character = _rich_card()
    au = AUMod(au_name='空壳 AU')
    return character, au, compose_effective_character_context(character, au)


def _case_single_relationship():
    character = _rich_card()
    layers = [_layer(2, '', forbidden_behaviors=[{'content': '直呼全名'}])]
    return character, None, compose_effective_character_context(character, None, layers)


CASES = {
    'rich': _case_rich,
    'many_patterns': _case_many_patterns,
    'only_incomplete_patterns': _case_only_incomplete_patterns,
    'minimal': _case_minimal,
    'other_gender': _case_other_gender,
    'other_gender_without_type': _case_other_gender_without_type,
    'other_gender_without_pronoun': _case_other_gender_without_pronoun,
    'snake_case_speech_tags': _case_snake_case_speech_tags,
    'empty_au': _case_empty_au,
    'single_relationship': _case_single_relationship,
}

SCENES = {
    'full': FULL_SCENE,
    'required_only': {'location': '雨夜街头', 'intent': '重逢'},
    'unknown_length': {**FULL_SCENE, 'desired_length': 'huge'},
    'short_length': {**FULL_SCENE, 'desired_length': 'short', 'secondary_characters': []},
    # 复审 F1：单值字段收到非字符串（含数字的数组、对象、数字）时，旧提示词原样写入并照常生成
    'non_string_scalars': {
        **FULL_SCENE,
        'location': [1],
        'time': {'h': 18},
        'tone': 5,
        'perspective': ['第三人称', 2],
        'scene_role': [None],
        'target_state': 3.5,
        'intent': ['写', 1],
        'scene_restrictions': [1, 2],
    },
}

STYLE_FRAGMENTS = {
    'none': None,
    'two': [SimpleNamespace(text='他没有回头。'), SimpleNamespace(text='风很大。\n第二行。')],
}


@pytest.mark.parametrize('language', ['zh', 'en'])
@pytest.mark.parametrize('style', list(STYLE_FRAGMENTS))
@pytest.mark.parametrize('scene', list(SCENES))
@pytest.mark.parametrize('case', list(CASES))
def test_prompt_is_byte_identical_to_legacy(case, scene, style, language):
    character, au, context = CASES[case]()
    args = (character, au, SCENES[scene], STYLE_FRAGMENTS[style])

    expected = legacy.build_prompt(*args, output_language=language, effective_context=context)
    actual = build_prompt(*args, output_language=language, effective_context=context)

    assert actual == expected


@pytest.mark.parametrize('language', ['zh', 'en'])
def test_prompt_without_effective_context_matches_legacy(language):
    character, au = _rich_card(), _au()
    expected = legacy.build_prompt(character, au, FULL_SCENE, None, output_language=language)
    assert build_prompt(character, au, FULL_SCENE, None, output_language=language) == expected


def test_unknown_output_language_falls_back_like_legacy():
    character, au, context = _case_rich()
    expected = legacy.build_prompt(
        character, au, FULL_SCENE, None, output_language='fr', effective_context=context,
    )
    actual = build_prompt(
        character, au, FULL_SCENE, None, output_language='fr', effective_context=context,
    )
    assert actual == expected


@pytest.mark.parametrize('language', ['zh', 'en'])
@pytest.mark.parametrize('scene', list(SCENES))
def test_user_prompt_helper_is_byte_identical(scene, language):
    assert _build_user(SCENES[scene], language) == legacy._build_user(SCENES[scene], language)


def test_requirement_list_is_returned_with_the_prompt():
    character, au, context = _case_rich()
    system, user, requirements = build_prompt_with_requirements(
        character, au, FULL_SCENE, None, effective_context=context,
    )
    assert (system, user) == build_prompt(character, au, FULL_SCENE, None, effective_context=context)
    assert requirements.items

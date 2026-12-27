"""EVAL-007 §3 要求清单：来源、分项、排除、截断、键与哈希。"""

import hashlib
import json

from characters.effective_context import compose_effective_character_context
from characters.models import AUMod, BaseCard
from generation.prompt import build_prompt_with_requirements
from generation.requirements import (
    REQUIREMENTS_COMPARE_VERSION,
    build_requirement_list,
    build_scene_requirement_list,
    content_hash,
    relationship_source,
)
from tests.test_generation_prompt_snapshot import (
    FULL_SCENE,
    _au,
    _case_many_patterns,
    _case_rich,
    _layer,
    _rich_card,
)


def _rich_list(scene=FULL_SCENE, language='zh'):
    character, au, context = _case_rich()
    return build_requirement_list(character, au, context, scene, language), context


def _by(requirements, source, field_name):
    return [item.values for item in requirements.select(source, field_name)]


def test_effective_items_follow_inherit_exclude_and_record_card_or_au_source():
    requirements, _ = _rich_list()

    labels = requirements.fields_from(('card', 'au'), 'quick_labels')
    # ql3 被 AU 排除，ql1 被关系排除，ql2 与 AU 同 ID 同内容时按 AU 计
    assert [(item.source, item.item_id, item.values['content']) for item in labels] == [
        ('au', 'au-ql1', '端正'),
        ('au', 'ql2', '嘴硬'),
    ]

    forbidden = requirements.fields_from(('card', 'au'), 'forbidden_behaviors')
    # fb2 被 AU 排除
    assert [(item.source, item.values['content']) for item in forbidden] == [
        ('card', '背叛同伴'),
        ('au', '逃课'),
    ]
    assert {item.dimension for item in forbidden} == {'red_lines'}


def test_relationship_items_keep_priority_order_and_skip_empty_relationships():
    requirements, context = _rich_list()
    first, empty, second = (relationship.id for relationship in context.relationships)

    assert requirements.relationship_order == (first, empty, second)
    assert not [item for item in requirements.items if item.source == relationship_source(empty)]

    first_source = relationship_source(first)
    assert _by(requirements, first_source, 'overall_tone') == [{'content': '默契但克制'}]
    assert _by(requirements, first_source, 'nicknames_for_others') == [
        {'calls': '林照', 'as': ['阿照', '照照']},
    ]
    assert requirements.first(first_source, 'forbidden_behaviors').dimension == 'red_lines'
    assert requirements.first(first_source, 'quick_labels').dimension == 'relationship'
    assert requirements.first(first_source, 'nicknames_for_others').dimension == 'relationship'


def test_scene_fields_map_to_scene_plot_length_and_red_line_dimensions():
    requirements, _ = _rich_list()
    dims = {item.field: item.dimension for item in requirements.items if item.source == 'scene'}
    assert dims == {
        'location': 'scene',
        'characters': 'scene',
        'secondary_characters': 'scene',
        'time': 'scene',
        'tone': 'scene',
        'perspective': 'scene',
        'scene_role': 'plot',
        'target_state': 'plot',
        'desired_length': 'length',
        'intent': 'plot',
        'scene_restrictions': 'red_lines',
    }


def test_unknown_length_tier_is_not_a_requirement():
    scene_only = build_scene_requirement_list({**FULL_SCENE, 'desired_length': 'huge'})
    assert scene_only.first('scene', 'desired_length') is None


def test_system_items_cover_language_narration_and_pronoun():
    requirements, _ = _rich_list(language='en')
    system = {item.field: item.values for item in requirements.items if item.source == 'system'}
    assert system == {
        'output_language': {'lang': 'en'},
        'narration': {'person': 'third'},
        'pronoun': {'pronoun': '他', 'gender': '他', 'gender_type': ''},
    }

    nameless = BaseCard(name='无名')
    minimal = build_requirement_list(
        nameless, None, compose_effective_character_context(nameless, None), {}, 'zh',
    )
    assert [item.field for item in minimal.items] == ['output_language', 'narration']


def test_patterns_beyond_five_are_listed_as_not_injected_and_incomplete_ones_are_dropped():
    character, au, context = _case_many_patterns()
    requirements = build_requirement_list(character, au, context, FULL_SCENE, 'zh')
    patterns = requirements.select('card', 'behavioral_patterns')

    assert [(item.item_id, item.injected) for item in patterns] == [
        ('p1', True), ('p2', True), ('p3', True), ('p4', True),
        ('p5', False), ('p6', False), ('p7', False),
    ]

    system, _, _ = build_prompt_with_requirements(
        character, au, FULL_SCENE, None, effective_context=context,
    )
    assert '触发4' in system
    assert '触发5' not in system


def test_keys_use_stable_ids_or_content_hash_and_short_ids_are_unique():
    requirements, _ = _rich_list()
    core_values = requirements.select('card', 'core_values')

    assert core_values[0].key == 'card|core_values|id:cv1'
    assert core_values[1].key == f'card|core_values|h:{content_hash({"content": "护短"})}'
    rids = [item.rid for item in requirements.items]
    assert len(rids) == len(set(rids))
    assert requirements.first('card', 'core_values').rid.startswith('P')
    assert requirements.first('scene', 'scene_restrictions').rid.startswith('F')
    assert requirements.compare_version == REQUIREMENTS_COMPARE_VERSION


def test_hash_is_sha256_of_canonical_json():
    raw = json.dumps({'content': '冷静'}, ensure_ascii=False, separators=(',', ':'))
    assert raw == '{"content":"冷静"}'
    assert content_hash({'content': '冷静'}) == hashlib.sha256(raw.encode('utf-8')).hexdigest()
    assert content_hash({'b': 1, 'a': 2}) == content_hash({'a': 2, 'b': 1})


def _card_au_fingerprint(character, au):
    """只看角色卡、AU 和系统层条目的 (键, 哈希)。"""
    requirements = build_requirement_list(
        character, au, compose_effective_character_context(character, au), FULL_SCENE, 'zh',
    )
    return dict(
        pair for pair, item in zip(requirements.fingerprint(), requirements.items)
        if item.source in ('card', 'au', 'system')
    )


def test_renaming_character_fandom_or_au_does_not_change_any_hash():
    original = _card_au_fingerprint(_rich_card(), _au())
    renamed = _card_au_fingerprint(
        _rich_card(name='另一个名字', fandom='另一部作品'), _au(au_name='改名后的 AU'),
    )
    assert renamed == original


def test_editing_one_item_changes_only_that_items_hash():
    original = _card_au_fingerprint(_rich_card(), _au())
    edited = _card_au_fingerprint(
        _rich_card(core_fears=[{'id': 'cf1', 'content': '失去所有人'}]), _au(),
    )
    assert edited.keys() == original.keys()
    assert [key for key in original if original[key] != edited[key]] == ['card|core_fears|id:cf1']


def test_participant_names_in_nicknames_are_values_but_relationship_name_is_not_needed():
    character = _rich_card()
    layer = _layer(2, '', nicknames_for_others=[{'calls': '林照', 'as': ['阿照']}])
    requirements = build_requirement_list(
        character, None, compose_effective_character_context(character, None, [layer]),
        {}, 'zh',
    )
    item = requirements.first(relationship_source(str(layer.relationship.id)), 'nicknames_for_others')
    assert item.values == {'calls': '林照', 'as': ['阿照']}
    assert item.as_dict()['hash'] == content_hash({'calls': '林照', 'as': ['阿照']})


def test_every_injected_content_value_appears_in_the_rendered_prompt():
    character, au, context = _case_rich()
    system, user, requirements = build_prompt_with_requirements(
        character, au, FULL_SCENE, None, effective_context=context,
    )
    prompt = system + '\n' + user
    for item in requirements.items:
        if not item.injected:
            continue
        for value in item.values.values():
            for piece in value if isinstance(value, list) else [value]:
                if item.source == 'system' or item.field == 'desired_length':
                    continue
                assert str(piece) in prompt, (item.rid, piece)


def test_au_with_no_fields_adds_no_au_requirements():
    character = _rich_card()
    au = AUMod(au_name='空壳 AU')
    requirements = build_requirement_list(
        character, au, compose_effective_character_context(character, au), {}, 'zh',
    )
    assert not [item for item in requirements.items if item.source == 'au']

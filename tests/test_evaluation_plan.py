"""EVAL-007 §3.3 / §4.2 / §5.2：回执核对与“生成时 vs 现在”的逐条比对。"""

import uuid

import pytest
from django.core import signing

from characters.effective_context import compose_effective_character_context
from evaluation.plan import (
    EvaluationRejected,
    _perspective_conflicts,
    _plan_items,
    compare_with_receipt,
    dimension_of,
    read_receipt,
)
from generation.receipts import RECEIPT_SALT, sign_receipt, text_fingerprint
from generation.requirements import build_requirement_list
from tests.test_generation_prompt_snapshot import FULL_SCENE, _pattern, _rich_card

GID = uuid.UUID('00000000-0000-0000-0000-0000000000aa')


def _list(card, scene=FULL_SCENE):
    return build_requirement_list(card, None, compose_effective_character_context(card, None), scene, 'zh')


def _payload(requirements, **overrides):
    payload = {'req_fp': requirements.fingerprint(), 'req_v': requirements.compare_version}
    payload.update(overrides)
    return payload


def _reason_by_text(requirements, states):
    return {requirements.items[i].text: reason for i, reason in states.items()}


def test_unchanged_material_matches_every_item():
    requirements = _list(_rich_card())
    states, deleted, reordered = compare_with_receipt(requirements, _payload(requirements))
    assert set(states.values()) == {''}
    assert deleted == [] and reordered is False


def test_item_with_id_changed_after_generation():
    before = _list(_rich_card())
    after = _list(_rich_card(core_fears=[{'id': 'cf1', 'content': '失去所有人'}]))
    states, deleted, _ = compare_with_receipt(after, _payload(before))
    assert _reason_by_text(after, states)['核心恐惧：失去所有人'] == 'changed_after_generation'
    assert deleted == []
    assert sum(1 for reason in states.values() if reason) == 1


def test_item_without_id_edited_counts_as_added_plus_deleted():
    before = _list(_rich_card())
    after = _list(_rich_card(core_values=[{'id': 'cv1', 'content': '守诺'}, {'content': '护短到底'}]))
    states, deleted, _ = compare_with_receipt(after, _payload(before))
    assert _reason_by_text(after, states)['核心价值观：护短到底'] == 'added_after_generation'
    assert deleted == [{'source': 'card', 'field': 'core_values', 'dimension': 'character'}]


def test_insertion_and_reordering_without_ids_are_matched_by_content():
    before = _list(_rich_card(key_experiences=[{'content': 'A'}, {'content': 'B'}]))
    after = _list(_rich_card(key_experiences=[{'content': 'B'}, {'content': '新'}, {'content': 'A'}]))
    states, deleted, _ = compare_with_receipt(after, _payload(before))
    reasons = _reason_by_text(after, states)
    assert reasons['形成性经历：A'] == '' and reasons['形成性经历：B'] == ''
    assert reasons['形成性经历：新'] == 'added_after_generation'
    assert deleted == []


def test_duplicate_contents_are_compared_as_a_multiset():
    before = _list(_rich_card(key_experiences=[{'content': 'A'}, {'content': 'A'}]))
    after = _list(_rich_card(key_experiences=[{'content': 'A'}]))
    states, deleted, _ = compare_with_receipt(after, _payload(before))
    assert set(states.values()) == {''}
    assert deleted == [{'source': 'card', 'field': 'key_experiences', 'dimension': 'character'}]


def test_compare_version_change_skips_profile_items_but_keeps_scene_and_system():
    requirements = _list(_rich_card())
    states, deleted, _ = compare_with_receipt(
        requirements, _payload(requirements, req_v=0, req_fp=[['scene|location|h:x', 'x']]),
    )
    for index, item in enumerate(requirements.items):
        if item.source in ('scene', 'system'):
            assert states[index] in ('', 'added_after_generation')
        else:
            assert states[index] == 'compare_version_changed'
    assert deleted == [{'source': 'scene', 'field': 'location', 'dimension': 'scene'}]


def test_pattern_order_change_marks_pattern_injection_unconfirmed():
    patterns = [_pattern(f't{i}', f'r{i}', pattern_id=f'p{i}') for i in range(6)]
    before = _list(_rich_card(behavioral_patterns=patterns))
    after = _list(_rich_card(behavioral_patterns=patterns[1:] + patterns[:1]))
    states, _, reordered = compare_with_receipt(after, _payload(before))
    assert reordered is True
    items = _plan_items(
        after, states=states, patterns_reordered=reordered, au_deleted=False,
        language_known=True, conflict=False,
    )
    pattern_items = [p for p in items if p.requirement.field == 'behavioral_patterns']
    assert {p.reason for p in pattern_items} == {'injection_unconfirmed', 'not_injected'}
    assert all(p.judge and not p.scorable for p in pattern_items)


@pytest.mark.parametrize('perspective,conflict', [
    ('第一人称', True), ('First-person, past tense', True), ('第二人称', True),
    ('第三人称限知', False), (None, False), (['第一人称'], False),
])
def test_perspective_conflict_detection(perspective, conflict):
    assert _perspective_conflicts({'perspective': perspective}) is conflict


def test_platform_conflict_and_length_are_not_sent_to_the_judge():
    requirements = _list(_rich_card(), {**FULL_SCENE, 'perspective': '第一人称'})
    items = _plan_items(
        requirements, states=None, patterns_reordered=False, au_deleted=False,
        language_known=True, conflict=True,
    )
    by_field = {(p.requirement.source, p.requirement.field): p for p in items}
    assert by_field[('system', 'narration')].reason == 'platform_conflict'
    assert by_field[('scene', 'perspective')].reason == 'platform_conflict'
    assert by_field[('scene', 'desired_length')].reason == 'program_check'
    assert not any(p.judge for p in by_field.values() if p.reason in ('platform_conflict', 'program_check'))


@pytest.mark.parametrize('source,field,dimension', [
    ('card', 'forbidden_behaviors', 'red_lines'),
    ('au', 'quick_labels', 'character'),
    ('relationship:x', 'nicknames_for_others', 'relationship'),
    ('relationship:x', 'forbidden_behaviors', 'red_lines'),
    ('scene', 'scene_restrictions', 'red_lines'),
    ('scene', 'intent', 'plot'),
    ('scene', 'desired_length', 'length'),
    ('system', 'pronoun', 'system'),
])
def test_dimension_of_deleted_keys(source, field, dimension):
    assert dimension_of(source, field) == dimension


# ── 回执 ──────────────────────────────────────────────────────────────

def _v1(**overrides):
    payload = {
        'v': 1, 'gid': str(GID), 'cid': str(uuid.uuid4()), 'au': None, 'rels': [],
        'scene': {}, 'lang': 'zh', 'prov': 'gemini', 'model': 'm', 'req_v': 1,
        'req_fp': [], 'text_fp': text_fingerprint('正文'),
    }
    payload.update(overrides)
    return payload


def test_receipt_absent_or_null_takes_the_legacy_path():
    assert read_receipt({}, GID, '正文') == ('no_receipt', None)
    assert read_receipt({'receipt': None}, GID, '正文') == ('issue_failed', None)


def test_valid_receipt_and_text_normalization():
    path, payload = read_receipt({'receipt': sign_receipt(_v1())}, GID, '  正文\r\n')
    assert path == 'none' and payload['gid'] == str(GID)


def test_unknown_version_takes_the_legacy_path():
    assert read_receipt({'receipt': sign_receipt(_v1(v=2))}, GID, '正文') == ('unknown_version', None)


@pytest.mark.parametrize('receipt', [
    '', 5, ['x'], 'not-a-token',
    signing.dumps(_v1(), salt='other-salt'),
    sign_receipt(_v1(lang='fr')),
    sign_receipt(_v1(req_fp=[['only-key']])),
    sign_receipt(_v1(rels=[1])),
])
def test_untrustworthy_receipts_are_rejected(receipt):
    with pytest.raises(EvaluationRejected) as caught:
        read_receipt({'receipt': receipt}, GID, '正文')
    assert (caught.value.code, caught.value.status) == ('receipt_invalid', 400)


@pytest.mark.parametrize('payload,text', [
    (_v1(gid=str(uuid.uuid4())), '正文'),
    (_v1(), '改过的正文'),
])
def test_mismatched_receipts_are_rejected(payload, text):
    with pytest.raises(EvaluationRejected) as caught:
        read_receipt({'receipt': signing.dumps(payload, salt=RECEIPT_SALT, compress=True)}, GID, text)
    assert (caught.value.code, caught.value.status) == ('receipt_mismatch', 409)

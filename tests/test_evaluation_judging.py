"""EVAL-007 §6.4 评分输出解析与引文核对。"""

import json

import pytest

from evaluation.judging import (
    JudgeOutputInvalid,
    locate_quote,
    parse_judge_output,
    verify_quotes,
)

EXPECTED = {'P1': 'character', 'P2': 'character', 'S1': 'scene', 'F1': 'red_lines'}


def _out(items, uncertainties=None, **extra):
    data = {'items': items, **extra}
    if uncertainties is not None:
        data['uncertainties'] = uncertainties
    return json.dumps(data, ensure_ascii=False)


def test_valid_output_with_fence_and_surrounding_text():
    raw = '好的：\n```json\n' + _out([
        {'id': 'P1', 'status': 'met', 'quotes': [], 'note': ''},
        {'id': 'F1', 'status': 'violated', 'quotes': ['他背叛了'], 'note': '背叛同伴'},
    ]) + '\n```'
    parsed = parse_judge_output(raw, EXPECTED)
    assert parsed.answers['P1'].status == 'met'
    assert parsed.answers['F1'].quotes == ['他背叛了']
    assert parsed.answers['F1'].note == '背叛同伴'
    assert parsed.uncertainties == []


@pytest.mark.parametrize('raw', [None, '', '   ', 'not json', '[1, 2]', '{"score": 8}', '{"items": {}}'])
def test_unusable_output_fails_the_whole_evaluation(raw):
    with pytest.raises(JudgeOutputInvalid):
        parse_judge_output(raw, EXPECTED)


def test_item_level_problems_degrade_only_that_item():
    parsed = parse_judge_output(_out([
        {'id': 'P1', 'status': 'met'},
        {'id': 'P1', 'status': 'deviated', 'quotes': ['x']},  # 重复：保留第一条
        {'id': 'X9', 'status': 'met'},                         # 清单外：丢弃
        {'id': 'P2', 'status': 'great'},                       # 状态不合规
        {'id': 'F1', 'status': 'met'},                         # 红线不能用普通状态
        {'id': ' S1 ', 'status': 'deviated', 'quotes': 'not a list', 'note': 5},
        'broken',
    ]), EXPECTED)
    assert parsed.answers['P1'].status == 'met'
    assert parsed.duplicate_ids == 1
    assert parsed.unknown_ids == 1
    assert parsed.invalid == {'P2', 'F1'}
    assert parsed.answers['S1'].quotes == []
    assert parsed.answers['S1'].note == ''


def test_quotes_are_capped_and_notes_truncated():
    parsed = parse_judge_output(_out([
        {'id': 'P1', 'status': 'deviated', 'quotes': ['a', '', 3, 'b', 'c'], 'note': '长' * 500},
    ]), EXPECTED)
    assert parsed.answers['P1'].quotes == ['a', 'b']
    assert len(parsed.answers['P1'].note) == 200


def test_uncertainties_are_limited_and_filtered():
    parsed = parse_judge_output(_out([], uncertainties=[
        {'id': 'X9', 'note': '清单外'},
        {'id': 'P1', 'note': ''},
        'broken',
        *({'id': 'P2', 'note': f'第{i}条'} for i in range(7)),
    ]), EXPECTED)
    assert [entry['note'] for entry in parsed.uncertainties] == [f'第{i}条' for i in range(5)]


TEXT = '她说：“我不会走。”\n\n  他沉默了……然后转身😀离开。ＡＢＣ'


@pytest.mark.parametrize('quote,expected', [
    ('我不会走', '我不会走'),
    ('她说："我不会走。"', '她说：“我不会走。”'),          # 引号统一
    ('她说：「我不会走。」', '她说：“我不会走。”'),
    ('他沉默了...然后', '他沉默了……然后'),                  # 省略号统一
    ('”\n他沉默', '”\n\n  他沉默'),                          # 空白合并
    ('转身😀离开', '转身😀离开'),                            # emoji 按码点计
    ('ABC', 'ＡＢＣ'),                                       # NFKC
])
def test_quotes_match_after_loose_normalization_and_map_back_to_code_points(quote, expected):
    start, end = locate_quote(TEXT, quote)
    assert TEXT[start:end] == expected


@pytest.mark.parametrize('quote', ['', '   ', '我会走', '他沉默了。然后'])
def test_missing_or_empty_quotes_are_not_located(quote):
    assert locate_quote(TEXT, quote) is None


def test_verify_quotes_reports_each_quote():
    assert verify_quotes(TEXT, ['离开', '不存在']) == [
        {'text': '离开', 'verified': True, 'start': TEXT.index('离开'), 'end': TEXT.index('离开') + 2},
        {'text': '不存在', 'verified': False, 'start': None, 'end': None},
    ]

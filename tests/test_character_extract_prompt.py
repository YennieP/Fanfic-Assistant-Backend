import pytest

from characters.extract import (
    EXTRACT_SYSTEM_PROMPT,
    EXTRACT_SYSTEM_PROMPT_EN,
    _fmt_time,
    build_extract_prompt,
    normalize_material,
)


@pytest.mark.parametrize(
    ('seconds', 'expected'),
    [
        (None, ''),
        (0, '00:00'),
        (12.3, '00:12.3'),
        (59.96, '01:00'),
        (75, '01:15'),
        (3725.5, '1:02:05.5'),
    ],
)
def test_fmt_time(seconds, expected):
    assert _fmt_time(seconds) == expected


def _material(*entries):
    return normalize_material({'kind': 'entries', 'entries': list(entries)})


def test_entries_prompt_labels_speakers_captions_and_flattens_newlines():
    material = _material(
        {'ref': 'a', 'kind': 'line', 'start': 1, 'end': 1, 'speaker': 'self',
         'original': '第一行\n第二行', 'translation': 'line one'},
        {'ref': 'b', 'kind': 'line', 'speaker': 'other', 'original': '你好'},
        {'ref': 'c', 'kind': 'line', 'speaker': 'unknown', 'original': '嗯'},
        {'ref': 'd', 'kind': 'observation', 'speaker': 'unknown', 'original': '一直在笑'},
        {'ref': 'e', 'kind': 'caption', 'speaker': 'unknown', 'speaker_name': None,
         'original': '[示例花字]'},
    )
    prompt = build_extract_prompt({'name': '示例人物A', 'core_values': ['诚实']}, material)

    assert '以下是角色 示例人物A 现有的角色卡' in prompt
    assert '核心价值观（高权重）：诚实' in prompt
    assert '[a] 00:01 本人：第一行 第二行 / 译文：line one' in prompt
    assert '[b] 无时间 其他人：你好' in prompt
    assert '[c] 无时间 未指定说话人：嗯' in prompt
    assert '[d] 无时间 观察：一直在笑' in prompt
    assert '[e] 无时间 花字：[示例花字]' in prompt
    assert '只有标为「本人」的条目是 示例人物A 说的话' in prompt
    assert '不能当作 示例人物A 的台词引用' in prompt


def test_english_entries_prompt_keeps_source_text():
    material = _material(
        {'ref': 'a', 'kind': 'line', 'start': 0, 'end': 2, 'speaker': 'self',
         'speaker_name': '知遥', 'original': '原句'},
        {'ref': 'b', 'kind': 'caption', 'speaker': 'unknown', 'original': '花字'},
    )
    prompt = build_extract_prompt({'name': 'Sample A'}, material, 'en')

    assert prompt.startswith('Here is the current character card for Sample A')
    assert '[a] 00:00–00:02 Self (知遥): 原句' in prompt
    assert '[b] no time Caption: 花字' in prompt
    assert 'not words spoken by anyone' in prompt


def test_text_prompt_has_no_entry_rules():
    prompt = build_extract_prompt(
        {'name': '示例人物A'}, normalize_material({'kind': 'text', 'text': '观察'}),
    )
    assert '<<<\n观察\n>>>' in prompt
    assert 'evidence 一律返回 []' in prompt
    assert '只有标为「本人」' not in prompt


def test_normalize_material_drops_unknown_keys():
    material = normalize_material({
        'kind': 'entries',
        'title': '示例标题',
        'source_id': 'x',
        'entries': [{'ref': ' a ', 'kind': 'line', 'speaker': 'self', 'original': ' 句 ',
                     'title': '示例标题', 'start': 1}],
    })
    assert material == {'kind': 'entries', 'entries': [{
        'ref': 'a', 'kind': 'line', 'start': 1.0, 'end': None, 'speaker': 'self',
        'speaker_name': '', 'original': '句', 'translation': '',
    }]}


@pytest.mark.parametrize('system', [EXTRACT_SYSTEM_PROMPT, EXTRACT_SYSTEM_PROMPT_EN])
def test_system_prompts_name_every_supported_field_and_output_keys(system):
    for field in (
        'coreValues', 'coreFears', 'keyExperiences', 'quickLabels', 'forbiddenBehaviors',
        'defaultState', 'emotionExpressionStyle', 'recoveryPattern',
        'behavioralPatterns', 'emotionalTriggers', '"evidence"', '"lowConfidence"',
    ):
        assert field in system

import pytest

from generation.prompt import _build_user


@pytest.mark.parametrize(
    ('tier', 'expected'),
    [
        ('short', 'Length：Short (under 300 words)'),
        ('medium', 'Length：Medium (300–800 words)'),
        ('long', 'Length：Long (800+ words)'),
    ],
)
def test_english_length_tiers_are_counted_in_words(tier, expected):
    prompt = _build_user({'desired_length': tier}, output_language='en')

    assert expected in prompt
    assert 'chars' not in prompt


@pytest.mark.parametrize(
    ('tier', 'expected'),
    [
        ('short', '篇幅：短篇（300字以内）'),
        ('medium', '篇幅：中篇（300～800字）'),
        ('long', '篇幅：长篇（800字以上）'),
    ],
)
def test_chinese_length_tiers_are_unchanged(tier, expected):
    assert expected in _build_user({'desired_length': tier}, output_language='zh')


def test_unknown_or_missing_length_tier_adds_no_length_line():
    assert 'Length' not in _build_user({'desired_length': 'huge'}, output_language='en')
    assert 'Length' not in _build_user({}, output_language='en')

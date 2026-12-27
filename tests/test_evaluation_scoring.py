"""EVAL-007 §6.2–§6.3 打分：k/n、分项分、总分（D1）、红线封顶、篇幅、未注入。"""

import pytest

from characters.models import BaseCard
from evaluation.judging import Answer, ParsedJudgeOutput
from evaluation.plan import EvaluationPlan, _plan_items
from evaluation.scoring import compose_reasoning, count_output, length_check, score_evaluation
from generation.requirements import _Builder

TEXT = '他把门关上，说：“我不会走。”她背叛了同伴。'


def _requirements(specs, language='zh'):
    builder = _Builder()
    for spec in specs:
        source, field_name, dimension, value = spec[:4]
        injected = spec[4] if len(spec) > 4 else True
        builder.add(
            source=source, field_name=field_name, dimension=dimension,
            values={'value': value}, injected=injected, text=str(value),
        )
    return builder.build(language, ())


def _plan(specs, *, language='zh', au_deleted=False, unavailable=None, language_known=True, deleted=None):
    requirements = _requirements(specs, language)
    items = _plan_items(
        requirements, states=None, patterns_reordered=False, au_deleted=au_deleted,
        language_known=language_known, conflict=False,
    )
    return EvaluationPlan(
        legacy_path='none', character=BaseCard(name='沈默'), au_mod=None,
        requirements=requirements, items=items, relationship_ids=[],
        output_language=language, language_known=language_known, scene={},
        generation_provider='gemini', generation_model='m',
        unavailable=unavailable or {}, deleted=deleted or [],
    )


def _answers(**by_rid):
    answers = {}
    for rid, value in by_rid.items():
        status, *rest = value if isinstance(value, tuple) else (value,)
        answers[rid] = Answer(status=status, quotes=list(rest[0]) if rest else [], note=rest[1] if len(rest) > 1 else '')
    return ParsedJudgeOutput(answers=answers, invalid=set(), unknown_ids=0, duplicate_ids=0, uncertainties=[])


def _dimension(result, name):
    return next(d for d in result['dimensions'] if d['dimension'] == name)


CHAR = ('card', 'quick_labels', 'character')


def test_k_counts_only_met_deviated_missing_with_verified_quotes():
    plan = _plan([(*CHAR, f'标签{i}') for i in range(6)])
    parsed = _answers(
        P1='met',
        P2=('deviated', ['我不会走']),
        P3=('missing', ['不存在的引文']),
        P4='not_triggered',
        P5='unclear',
    )  # P6 没有回答
    result = score_evaluation(plan, parsed, TEXT)
    character = _dimension(result, 'character')
    assert (character['k'], character['n'], character['score']) == (2, 6, 5)
    reasons = {entry['rid']: entry['reason'] for entry in result['item_results']}
    assert reasons['P3'] == 'quote_unverified'
    assert reasons['P6'] == 'no_answer'
    assert character['counts'] == {
        'met': 1, 'deviated': 1, 'missing': 1, 'not_triggered': 1, 'unclear': 1, 'no_answer': 1,
    }


@pytest.mark.parametrize('met,k,score', [(1, 4, 3), (1, 8, 1), (3, 4, 8), (0, 3, 0), (5, 5, 10)])
def test_dimension_score_rounds_half_up(met, k, score):
    specs = [(*CHAR, f'标签{i}') for i in range(k)]
    answers = {f'P{i + 1}': ('met' if i < met else ('deviated', ['我不会走'])) for i in range(k)}
    result = score_evaluation(_plan(specs), _answers(**answers), TEXT)
    assert _dimension(result, 'character')['score'] == score


def _four_dimension_plan():
    return _plan([
        *[(*CHAR, f'c{i}') for i in range(10)],
        ('relationship:r1', 'overall_tone', 'relationship', '默契'),
        ('scene', 'location', 'scene', '天台'),
        ('scene', 'intent', 'plot', '和解'),
        ('card', 'forbidden_behaviors', 'red_lines', '背叛同伴'),
    ])


def test_total_weights_character_half_and_averages_the_rest():
    # 人设 7 / 关系 10 / 场景 0 / 情节 10 → 3.5 + (10 + 0 + 10) / 3 / 2 = 6.8333 → 6.8
    answers = {f'P{i + 1}': 'met' if i < 7 else ('deviated', ['我不会走']) for i in range(10)}
    answers.update(R1='met', S1=('deviated', ['我不会走']), G1='met', F1='not_violated')
    result = score_evaluation(_four_dimension_plan(), _answers(**answers), TEXT)
    assert result['total_score'] == 6.8
    assert result['basis']['components'][0] == {'dimension': 'character', 'weight': 0.5, 'score': 7}
    assert result['basis']['capped'] is False
    assert result['basis']['uncapped_total'] == 6.8


def test_total_equals_character_when_nothing_else_is_scored():
    plan = _plan([(*CHAR, 'a'), ('scene', 'location', 'scene', '天台')])
    result = score_evaluation(plan, _answers(P1='met', S1='unclear'), TEXT)
    assert result['total_score'] == 10.0
    assert _dimension(result, 'scene')['status'] == 'not_evaluated'
    assert _dimension(result, 'scene')['reason'] == 'nothing_scorable'


def test_no_total_without_character_score():
    plan = _plan([(*CHAR, 'a'), ('scene', 'location', 'scene', '天台')])
    result = score_evaluation(plan, _answers(P1='not_triggered', S1='met'), TEXT)
    assert result['total_score'] is None
    assert result['character_score'] is None
    assert '总分' not in compose_reasoning(result)


def test_verified_red_line_violation_caps_total():
    answers = {f'P{i + 1}': 'met' for i in range(10)}
    answers.update(R1='met', S1='met', G1='met', F1=('violated', ['她背叛了同伴'], '背叛'))
    result = score_evaluation(_four_dimension_plan(), _answers(**answers), TEXT)
    assert result['total_score'] == 3.0
    assert result['basis']['capped'] is True
    assert result['basis']['capped_by'] == ['F1']
    assert result['basis']['uncapped_total'] == 10.0
    assert result['red_lines'][0]['verdict'] == 'violated'
    assert '因红线 F1 封顶' in compose_reasoning(result)


def test_unverified_violation_is_possible_and_does_not_cap():
    answers = {f'P{i + 1}': 'met' for i in range(10)}
    answers.update(R1='met', S1='met', G1='met', F1=('violated', ['编造的引文'], '疑似'))
    parsed = _answers(**answers)
    parsed.uncertainties = [{'rid': 'P1', 'note': '模型不确定'}]
    result = score_evaluation(_four_dimension_plan(), parsed, TEXT)
    assert result['total_score'] == 10.0
    assert result['red_lines'][0]['verdict'] == 'possible_violation'
    assert result['uncertainties'][0] == {'rid': 'F1', 'kind': 'possible_violation', 'note': '疑似'}
    assert result['uncertainties'][1] == {'rid': 'P1', 'kind': 'model', 'note': '模型不确定'}
    assert '可能违反红线 F1' in compose_reasoning(result)


def test_low_total_below_cap_still_reports_the_violation():
    plan = _plan([(*CHAR, 'a'), ('card', 'forbidden_behaviors', 'red_lines', '背叛')])
    result = score_evaluation(plan, _answers(P1=('deviated', ['我不会走']), F1=('violated', ['背叛了'])), TEXT)
    assert result['total_score'] == 0.0
    assert result['basis']['capped_by'] == ['F1']


def test_not_injected_items_are_judged_but_not_counted():
    plan = _plan([(*CHAR, 'a'), ('card', 'behavioral_patterns', 'character', 'b', False)])
    result = score_evaluation(plan, _answers(P1='met', P2=('deviated', ['我不会走'])), TEXT)
    entry = result['item_results'][1]
    assert entry['status'] == 'deviated' and entry['counted'] is False and entry['reason'] == 'not_injected'
    assert _dimension(result, 'character')['k'] == 1
    assert result['basis']['not_injected'] == {'n': 1, 'm': 1}


def test_dimension_status_not_applicable_and_shared_reason():
    plan = _plan([(*CHAR, 'a'), (*CHAR, 'b')], au_deleted=True)
    result = score_evaluation(plan, _answers(), TEXT)
    assert _dimension(result, 'character')['status'] == 'not_evaluated'
    assert _dimension(result, 'character')['reason'] == 'au_deleted'
    assert _dimension(result, 'relationship')['reason'] == 'no_relationship'
    assert _dimension(result, 'scene')['reason'] == 'no_scene_fields'
    assert _dimension(result, 'red_lines')['status'] == 'not_applicable'
    assert compose_reasoning(result) == '角色言行未评估'


def test_unavailable_scene_marks_scene_plot_length_and_red_lines():
    unavailable = {'scene': 'no_scene', 'plot': 'no_scene', 'length': 'no_scene'}
    plan = _plan([(*CHAR, 'a')], unavailable=unavailable)
    result = score_evaluation(plan, _answers(P1='met'), TEXT)
    assert _dimension(result, 'scene')['status'] == 'not_evaluated'
    assert _dimension(result, 'plot')['reason'] == 'no_scene'
    assert _dimension(result, 'red_lines')['reason'] == 'no_scene'
    assert result['length_check'] == {'status': 'not_evaluated', 'reason': 'no_scene'}


@pytest.mark.parametrize('text,language,count', [
    ('她说：“好。”\n\n  他没回头。', 'zh', 12),
    ('  She said, "Fine."\n\nHe did not turn.  ', 'en', 7),
    ('   ', 'en', 0),
])
def test_count_output_matches_frontend_rules(text, language, count):
    assert count_output(text, language) == count


@pytest.mark.parametrize('tier,count,result', [
    ('short', 360, 'within'),
    ('short', 361, 'too_long'),
    ('medium', 240, 'within'),
    ('medium', 239, 'too_short'),
    ('medium', 960, 'within'),
    ('medium', 961, 'too_long'),
    ('long', 640, 'within'),
    ('long', 639, 'too_short'),
])
def test_length_tolerance_is_twenty_percent_around_tier_boundaries(tier, count, result):
    plan = _plan([('scene', 'desired_length', 'length', tier)], language='en')
    check = length_check(plan, ' '.join(['w'] * count))
    assert check['result'] == result
    assert check['unit'] == 'words' and check['count'] == count and check['rid'] == 'L1'


def test_length_not_applicable_or_unknown_language():
    assert length_check(_plan([(*CHAR, 'a')]), TEXT)['status'] == 'not_applicable'
    plan = _plan([('scene', 'desired_length', 'length', 'short')], language_known=False)
    assert length_check(plan, TEXT)['reason'] == 'no_language'
    zh = length_check(_plan([('scene', 'desired_length', 'length', 'short')]), TEXT)
    assert (zh['unit'], zh['count'], zh['result']) == ('chars', count_output(TEXT, 'zh'), 'within')


def test_dimension_emptied_after_generation_is_not_evaluated_not_not_applicable():
    deleted = [
        {'source': 'relationship:r1', 'field': 'overall_tone', 'dimension': 'relationship'},
        {'source': 'card', 'field': 'forbidden_behaviors', 'dimension': 'red_lines'},
    ]
    plan = _plan([(*CHAR, 'a')], deleted=deleted)
    result = score_evaluation(plan, _answers(P1='met'), TEXT)
    for name in ('relationship', 'red_lines'):
        assert _dimension(result, name)['status'] == 'not_evaluated'
        assert _dimension(result, name)['reason'] == 'deleted_after_generation'
    # 没被删的空分项仍是不适用；有剩余条目的分项照常打分，总分不变
    assert _dimension(result, 'scene')['status'] == 'not_applicable'
    assert _dimension(result, 'character')['score'] == 10
    assert result['total_score'] == 10.0
    assert compose_reasoning(result) == '总分 10.0；角色言行 10 分（基于 1/1 条）；关系互动未评估'


def test_partially_deleted_dimension_is_still_scored():
    deleted = [{'source': 'card', 'field': 'quick_labels', 'dimension': 'character'}]
    plan = _plan([(*CHAR, 'a')], deleted=deleted)
    result = score_evaluation(plan, _answers(P1='met'), TEXT)
    assert _dimension(result, 'character')['status'] == 'scored'


def test_reasoning_names_the_requirement_and_the_model_note():
    long_text = '一个非常非常长的' * 10
    plan = _plan([
        (*CHAR, '冷静'),
        (*CHAR, long_text),
        ('card', 'forbidden_behaviors', 'red_lines', '迁怒  无辜'),
        ('card', 'forbidden_behaviors', 'red_lines', '背叛'),
    ])
    result = score_evaluation(plan, _answers(
        P1=('deviated', ['我不会走'], '语气\n太急'),
        P2=('missing', ['他把门关上']),
        F1=('violated', ['她背叛了同伴'], '迁怒'),
        F2=('violated', ['编造的引文']),
    ), TEXT)
    reasoning = compose_reasoning(result)
    assert '偏离 P1「冷静」（语气 太急）' in reasoning
    assert f'未完成 P2「{long_text[:40]}…」' in reasoning
    assert '违反红线 F1「迁怒 无辜」（迁怒）' in reasoning
    assert '可能违反红线 F2「背叛」（引文未核实）' in reasoning
    assert reasoning.startswith('总分 0.0（因红线 F1 封顶）')

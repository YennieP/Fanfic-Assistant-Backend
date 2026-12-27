"""EVAL-007 第 3d 步：作者整体分接口与“判对 / 判错”反馈接口。"""

import uuid
from decimal import ROUND_HALF_UP, Decimal

import pytest

from evaluation.models import ConsistencyScore, EvaluationFeedback
from tests.api.test_evaluation import judge_json
from tests.api.test_evaluation_eval007 import TEXT, JudgeProvider, _evaluate, _generate, _use_judge
from tests.factories import BaseCardFactory


def _new_record(user, **fields):
    defaults = {
        'user': user,
        'generated_text': '她没有退让。',
        'score': 6,
        'judge_reasoning': '总分 6.5',
        'judge_model': 'fake',
        'schema_version': 1,
        'legacy_path': 'none',
        'total_score': 6.5,
        'dimensions': [
            {'dimension': 'character', 'status': 'scored', 'score': 6},
            {'dimension': 'relationship', 'status': 'not_applicable'},
            {'dimension': 'red_lines', 'status': 'scored'},
        ],
        'requirements': [
            {'rid': 'Y1', 'dimension': 'system', 'judge': True},
            {'rid': 'P1', 'dimension': 'character', 'judge': True},
            {'rid': 'P2', 'dimension': 'character', 'judge': False},
            {'rid': 'F1', 'dimension': 'red_lines', 'judge': True},
            {'rid': 'L1', 'dimension': 'length', 'judge': False},
        ],
    }
    defaults.update(fields)
    return ConsistencyScore.objects.create(**defaults)


def _legacy_record(user):
    return ConsistencyScore.objects.create(
        user=user, generated_text='旧记录', score=7, judge_reasoning='像', judge_model='fake',
    )


def _rate(api_client, record_id, data):
    return api_client.patch(
        f'/api/evaluation/score/{record_id}/overall-rating/', data=data, format='json',
    )


def _feedback(api_client, record_id, **data):
    return api_client.put(f'/api/evaluation/score/{record_id}/feedback/', data=data, format='json')


@pytest.fixture
def author(api_client, user_factory):
    user = user_factory()
    api_client.force_authenticate(user=user)
    return user


# ── 整体分 ───────────────────────────────────────────────────


@pytest.mark.django_db
def test_overall_rating_writes_and_returns_composite(api_client, author):
    record = _new_record(author)

    response = _rate(api_client, record.id, {'overallUserRating': 9})

    assert response.status_code == 200
    body = response.json()
    assert body['evaluationId'] == str(record.id)
    assert body['overallUserRating'] == 9
    assert body['totalScore'] == 6.5
    assert body['finalScore'] == 8.3  # 9 × 0.7 + 6.5 × 0.3 = 8.25，四舍五入为 8.3
    assert body['overallUserRatedAt']
    record.refresh_from_db()
    assert record.overall_user_rating == 9
    assert record.overall_user_rated_at is not None
    # 作者评分不改写模型结果，也不动旧口径的作者评分
    assert record.total_score == 6.5 and record.score == 6 and record.user_rating is None


@pytest.mark.django_db
def test_overall_rating_on_capped_total_uses_capped_value(api_client, author):
    record = _new_record(author, total_score=3.0)

    body = _rate(api_client, record.id, {'overallUserRating': 9}).json()

    assert body['finalScore'] == 7.2  # 样稿例：作者 9 分、封顶 3.0 → 7.2


@pytest.mark.django_db
def test_overall_rating_without_total_has_no_composite(api_client, author):
    record = _new_record(author, total_score=None, score=None)

    body = _rate(api_client, record.id, {'overallUserRating': 8}).json()

    assert body['overallUserRating'] == 8
    assert body['totalScore'] is None
    assert body['finalScore'] is None


@pytest.mark.django_db
def test_overall_rating_can_be_changed(api_client, author):
    record = _new_record(author)
    _rate(api_client, record.id, {'overallUserRating': 3})

    body = _rate(api_client, record.id, {'overallUserRating': 10}).json()

    assert body['overallUserRating'] == 10
    record.refresh_from_db()
    assert record.overall_user_rating == 10


@pytest.mark.django_db
@pytest.mark.parametrize('value, stored', [(0, 0), (10, 10), (7.0, 7), ('8', 8), (' 5 ', 5)])
def test_overall_rating_accepts_integer_values(api_client, author, value, stored):
    record = _new_record(author)

    response = _rate(api_client, record.id, {'overallUserRating': value})

    assert response.status_code == 200
    assert response.json()['overallUserRating'] == stored


@pytest.mark.django_db
@pytest.mark.parametrize('value', [-1, 11, 7.5, '7.5', 'abc', '', True, False, None, [8], {'v': 8}, '٣'])
def test_overall_rating_rejects_non_integer_or_out_of_range(api_client, author, value):
    record = _new_record(author)

    response = _rate(api_client, record.id, {'overallUserRating': value})

    assert response.status_code == 400
    assert response.json()['code'] == 'invalid_overall_user_rating'
    record.refresh_from_db()
    assert record.overall_user_rating is None


@pytest.mark.django_db
def test_overall_rating_requires_the_field(api_client, author):
    record = _new_record(author)

    response = _rate(api_client, record.id, {'userRating': 8})

    assert response.status_code == 400
    assert response.json()['code'] == 'missing_overall_user_rating'


@pytest.mark.django_db
def test_overall_rating_rejects_legacy_records(api_client, author):
    record = _legacy_record(author)

    response = _rate(api_client, record.id, {'overallUserRating': 8})

    assert response.status_code == 409
    assert response.json()['code'] == 'legacy_evaluation_record'
    record.refresh_from_db()
    assert record.overall_user_rating is None


@pytest.mark.django_db
def test_overall_rating_hides_other_users_records(api_client, author, user_factory):
    other = _new_record(user_factory())

    response = _rate(api_client, other.id, {'overallUserRating': 8})

    assert response.status_code == 404
    assert response.json()['code'] == 'evaluation_not_found'
    other.refresh_from_db()
    assert other.overall_user_rating is None


@pytest.mark.django_db
def test_overall_rating_unknown_record_and_anonymous(api_client, user_factory):
    record = _new_record(user_factory())
    assert _rate(api_client, record.id, {'overallUserRating': 8}).status_code == 401

    api_client.force_authenticate(user=record.user)
    response = _rate(api_client, uuid.uuid4(), {'overallUserRating': 8})
    assert response.status_code == 404


@pytest.mark.django_db
def test_old_rate_endpoint_on_new_record_keeps_branch_two(api_client, author):
    """过渡期旧前端给新记录打分：写 user_rating，final_score 走 §7.2 第 2 个分支。"""
    record = _new_record(author)

    response = api_client.patch(
        f'/api/evaluation/score/{record.id}/rate/', data={'userRating': 8}, format='json',
    )

    assert response.status_code == 200
    assert response.json()['finalScore'] == 7.4  # 8 × 0.7 + 6 × 0.3
    record.refresh_from_db()
    assert record.user_rating == 8 and record.overall_user_rating is None


# ── 判对 / 判错 ──────────────────────────────────────────────


@pytest.mark.django_db
def test_feedback_on_whole_dimension_is_saved(api_client, author):
    record = _new_record(author)

    response = _feedback(api_client, record.id, dimension='character', verdict='incorrect')

    assert response.status_code == 200
    body = response.json()
    assert body['evaluationId'] == str(record.id)
    assert [(f['dimension'], f['req'], f['verdict']) for f in body['feedback']] == [
        ('character', '', 'incorrect'),
    ]
    assert body['feedback'][0]['updatedAt']
    saved = EvaluationFeedback.objects.get(evaluation=record)
    assert (saved.dimension, saved.req, saved.verdict) == ('character', '', 'incorrect')


@pytest.mark.django_db
def test_feedback_does_not_touch_scores(api_client, author):
    record = _new_record(author, total_score=3.0)

    _feedback(api_client, record.id, dimension='red_lines', verdict='incorrect')

    record.refresh_from_db()
    assert record.total_score == 3.0 and record.score == 6


@pytest.mark.django_db
def test_feedback_null_req_means_whole_dimension(api_client, author):
    record = _new_record(author)

    response = _feedback(api_client, record.id, dimension='character', req=None, verdict='correct')

    assert response.status_code == 200
    assert response.json()['feedback'][0]['req'] == ''


@pytest.mark.django_db
def test_feedback_upserts_the_same_target(api_client, author):
    record = _new_record(author)
    _feedback(api_client, record.id, dimension='character', verdict='incorrect')
    first = EvaluationFeedback.objects.get(evaluation=record)

    response = _feedback(api_client, record.id, dimension='character', verdict='correct')

    assert response.status_code == 200
    rows = list(EvaluationFeedback.objects.filter(evaluation=record))
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert rows[0].verdict == 'correct'
    assert rows[0].created_at == first.created_at
    assert rows[0].updated_at >= first.updated_at


@pytest.mark.django_db
def test_feedback_on_items_and_dimensions_are_separate_targets(api_client, author):
    record = _new_record(author)
    _feedback(api_client, record.id, dimension='character', verdict='incorrect')
    _feedback(api_client, record.id, dimension='character', req='P1', verdict='correct')

    body = _feedback(api_client, record.id, dimension='red_lines', req='F1', verdict='incorrect').json()

    assert [(f['dimension'], f['req'], f['verdict']) for f in body['feedback']] == [
        ('character', '', 'incorrect'),
        ('character', 'P1', 'correct'),
        ('red_lines', 'F1', 'incorrect'),
    ]


@pytest.mark.django_db
def test_feedback_get_lists_current_feedback(api_client, author):
    record = _new_record(author)
    assert api_client.get(f'/api/evaluation/score/{record.id}/feedback/').json()['feedback'] == []
    _feedback(api_client, record.id, dimension='character', verdict='incorrect')

    body = api_client.get(f'/api/evaluation/score/{record.id}/feedback/').json()

    assert [(f['dimension'], f['req'], f['verdict']) for f in body['feedback']] == [
        ('character', '', 'incorrect'),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize('data', [
    {'verdict': 'correct'},
    {'dimension': '', 'verdict': 'correct'},
    {'dimension': ['character'], 'verdict': 'correct'},
    {'dimension': 'character'},
    {'dimension': 'character', 'verdict': 'wrong'},
    {'dimension': 'character', 'verdict': True},
    {'dimension': 'character', 'req': 1, 'verdict': 'correct'},
    {'dimension': 'character', 'req': 'P' * 65, 'verdict': 'correct'},
])
def test_feedback_rejects_malformed_input(api_client, author, data):
    record = _new_record(author)

    response = _feedback(api_client, record.id, **data)

    assert response.status_code == 400
    assert response.json()['code'] == 'invalid_feedback'
    assert not EvaluationFeedback.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize('dimension, req', [
    ('scene', ''),          # 这条评估里没有的分项
    ('length', ''),         # 篇幅是程序计数，不在分项列表里
    ('character', 'P2'),    # 没交给评分模型判定的条目
    ('character', 'F1'),    # 别的分项的条目
    ('character', 'P9'),    # 不存在的条目
    ('system', 'Y1'),       # 系统条目不属于任何分项
])
def test_feedback_rejects_targets_not_in_the_evaluation(api_client, author, dimension, req):
    record = _new_record(author)

    response = _feedback(api_client, record.id, dimension=dimension, req=req, verdict='incorrect')

    assert response.status_code == 400
    assert response.json()['code'] == 'feedback_target_not_found'
    assert not EvaluationFeedback.objects.exists()


@pytest.mark.django_db
def test_feedback_tolerates_malformed_stored_json(api_client, author):
    record = _new_record(author, dimensions=['character', None], requirements=None)

    response = _feedback(api_client, record.id, dimension='character', verdict='incorrect')

    assert response.status_code == 400
    assert response.json()['code'] == 'feedback_target_not_found'


@pytest.mark.django_db
def test_feedback_rejects_legacy_records(api_client, author):
    record = _legacy_record(author)

    response = _feedback(api_client, record.id, dimension='character', verdict='incorrect')

    assert response.status_code == 409
    assert response.json()['code'] == 'legacy_evaluation_record'


@pytest.mark.django_db
def test_feedback_refuses_other_users_evaluations(api_client, author, user_factory):
    other = _new_record(user_factory())

    put = _feedback(api_client, other.id, dimension='character', verdict='incorrect')
    get = api_client.get(f'/api/evaluation/score/{other.id}/feedback/')

    assert put.status_code == 404 and put.json()['code'] == 'evaluation_not_found'
    assert get.status_code == 404
    assert not EvaluationFeedback.objects.exists()


@pytest.mark.django_db
def test_feedback_requires_login(api_client, user_factory):
    record = _new_record(user_factory())

    assert _feedback(api_client, record.id, dimension='character', verdict='incorrect').status_code == 401
    assert api_client.get(f'/api/evaluation/score/{record.id}/feedback/').status_code == 401


@pytest.mark.django_db
def test_feedback_stays_with_the_old_evaluation_after_reevaluation(api_client, author):
    first = _new_record(author)
    _feedback(api_client, first.id, dimension='character', verdict='incorrect')
    second = _new_record(author)

    assert api_client.get(f'/api/evaluation/score/{second.id}/feedback/').json()['feedback'] == []
    assert EvaluationFeedback.objects.get().evaluation_id == first.id


@pytest.mark.django_db
def test_feedback_and_rating_on_a_real_evaluation(api_client, make_user_with_key, monkeypatch):
    """从真实生成、评估接口拿到的记录上打分和标记：分项代码与要求编号取自评估响应。"""
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    character = BaseCardFactory(
        owner=user, name='陈默',
        quick_labels=[{'id': 'q-calm', 'content': '冷静'}],
        forbidden_behaviors=[{'id': 'fb-1', 'content': '迁怒无辜'}],
    )
    done = _generate(api_client, monkeypatch, character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(
        ('P1', 'met'), ('S1', 'met'), ('G1', 'met'), ('F1', 'not_violated'),
        ('Y1', 'met'), ('Y2', 'met'),
    )))
    evaluated = _evaluate(api_client, done)
    assert evaluated.status_code == 200
    body = evaluated.json()
    evaluation_id = body['evaluationId']
    red_line = body['redLines'][0]

    feedback = _feedback(
        api_client, evaluation_id, dimension=red_line['dimension'], req=red_line['rid'], verdict='incorrect',
    )
    rated = _rate(api_client, evaluation_id, {'overallUserRating': 9})

    assert feedback.status_code == 200
    assert feedback.json()['feedback'][0]['dimension'] == 'red_lines'
    assert rated.status_code == 200
    total = body['totalScore']
    expected = (Decimal('6.3') + Decimal('0.3') * Decimal(str(total))).quantize(Decimal('0.1'), ROUND_HALF_UP)
    assert rated.json()['finalScore'] == float(expected)
    record = ConsistencyScore.objects.get(id=evaluation_id)
    assert record.generated_text == TEXT
    assert record.feedback.count() == 1


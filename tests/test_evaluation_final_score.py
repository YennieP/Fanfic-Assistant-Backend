"""EVAL-007 §7.2：final_score 四个分支、空值，以及 __str__、admin、rate 接口对新记录的处理。"""

import datetime

import pytest
from django.utils import timezone

from evaluation.models import ConsistencyScore
from tests.factories import BaseCardFactory


def _record(**fields):
    defaults = dict(generated_text='正文', judge_reasoning='理由', judge_model='m')
    defaults.update(fields)
    return ConsistencyScore(**defaults)


@pytest.mark.parametrize('fields,expected', [
    # 1. 作者整体分与总分
    (dict(schema_version=1, overall_user_rating=9, total_score=7.3, score=6), 8.5),
    # 百分位为 5 时四舍五入（与总分一致），不用 round 的银行家舍入
    (dict(schema_version=1, overall_user_rating=9, total_score=6.5, score=6), 8.3),
    (dict(schema_version=1, overall_user_rating=8, total_score=7.5, score=7), 7.9),
    (dict(schema_version=1, overall_user_rating=0, total_score=0.5, score=1), 0.2),
    (dict(schema_version=1, overall_user_rating=9, total_score=3.0, score=8), 7.2),
    (dict(schema_version=1, overall_user_rating=10, total_score=10.0, score=10), 10.0),
    # 1'. 作者打了整体分但没有总分
    (dict(schema_version=1, overall_user_rating=9, total_score=None, score=None, user_rating=8), None),
    # 2. 旧口径作者评分 + 有效角色分（旧记录，或旧前端产生的新记录）
    (dict(schema_version=None, user_rating=8, score=6), 7.4),
    (dict(schema_version=1, user_rating=8, score=6, total_score=7.0), 7.4),
    # 3. 只有模型分
    (dict(schema_version=1, total_score=7.3, score=6), 7.3),
    (dict(schema_version=1, total_score=None, score=None), None),
    (dict(schema_version=None, score=6), 6.0),
    # 2 不成立时退到 3：新记录角色分为空
    (dict(schema_version=1, user_rating=8, score=None, total_score=None), None),
    # 4. 都没有
    (dict(schema_version=None, score=None), None),
    (dict(schema_version=None, score=None, user_rating=7), None),
])
def test_final_score_branches(fields, expected):
    assert _record(**fields).final_score == expected


@pytest.mark.django_db
def test_str_distinguishes_old_and_new_records():
    character = BaseCardFactory(name='沈默')
    created = timezone.make_aware(datetime.datetime(2026, 12, 27, 12))
    old = _record(character=character, score=7)
    new = _record(character=character, score=None, total_score=None, schema_version=1)
    old.created_at = new.created_at = created
    assert str(old) == '沈默 7/10 (2026-12-27)'
    assert str(new) == '沈默 总分 — · 角色言行 — (v1, 2026-12-27)'
    new.total_score, new.score = 7.3, 6
    assert str(new) == '沈默 总分 7.3 · 角色言行 6 (v1, 2026-12-27)'
    assert str(_record(score=None)) == '已删除角色 None/10 (未保存)'


@pytest.mark.django_db
def test_admin_changelist_renders_old_and_new_records(client, django_user_model):
    admin = django_user_model.objects.create_superuser('admin-eval', 'a@test.local', 'pw-for-test-only')
    character = BaseCardFactory()
    ConsistencyScore.objects.create(character=character, generated_text='a', score=7,
                                    judge_reasoning='r', judge_model='m')
    ConsistencyScore.objects.create(character=character, generated_text='b', score=None,
                                    judge_reasoning='r', judge_model='m', schema_version=1,
                                    total_score=None, legacy_path='no_receipt')
    client.force_login(admin)
    response = client.get('/admin/evaluation/consistencyscore/')
    assert response.status_code == 200
    # “今天”的口径有已知时区问题（OBS-006），这里只核对页面能渲染、两种平均分分开给出
    assert set(response.context['summary']) == {
        'today_count', 'today_avg_score', 'today_avg_total_score',
    }


@pytest.mark.django_db
def test_rate_endpoint_handles_new_record_without_character_score(api_client, user_factory):
    user = user_factory()
    record = ConsistencyScore.objects.create(
        user=user, character=BaseCardFactory(owner=user), generated_text='a', score=None,
        judge_reasoning='r', judge_model='m', schema_version=1, total_score=6.5,
    )
    api_client.force_authenticate(user=user)
    response = api_client.patch(f'/api/evaluation/score/{record.id}/rate/', data={'userRating': 8}, format='json')
    assert response.status_code == 200
    assert response.json() == {
        'evaluationId': str(record.id), 'userRating': 8, 'llmScore': None, 'finalScore': 6.5,
    }

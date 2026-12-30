"""UX-007 H0b：GET /api/activity/recent/ 与 /api/auth/me/ 的注册日期。

覆盖：时区与 limit 校验、未登录、只看自己的记录、按请求时区分日、
同日同对象同动作合并（时间取最近、对象名取最近、入库段数相加）、
不同动作不合并、按最近时间倒序与 limit、对象是否还在。
"""
import uuid
from datetime import datetime, timezone

import pytest

from activity.models import ActivityRecord
from characters.models import BaseCard
from tests.factories import BaseCardFactory, UserFactory

A = ActivityRecord.Action
T = ActivityRecord.ObjectType
URL = '/api/activity/recent/'


def _at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def _rec(user, when, action=A.UPDATE, object_type=T.CHARACTER, object_id=None, name='沈知遥', count=None):
    return ActivityRecord.objects.create(
        user=user, action=action, object_type=object_type,
        object_id=object_id or uuid.uuid4(), object_name=name, count=count, created_at=when,
    )


@pytest.fixture
def author(db, api_client):
    user = UserFactory()
    api_client.force_authenticate(user=user)
    return user


def _get(api_client, **params):
    params.setdefault('tz', 'Asia/Shanghai')
    return api_client.get(URL, params)


@pytest.mark.django_db
def test_requires_login(api_client):
    assert api_client.get(URL, {'tz': 'UTC'}).status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize(
    'tz', [None, '', 'Mars/Olympus', '../etc/passwd', 'x' * 65, 'America', 'Asia', 'Etc', 'US'],
)
def test_rejects_missing_or_unknown_timezone(api_client, author, tz):
    params = {} if tz is None else {'tz': tz}
    response = api_client.get(URL, params)
    assert response.status_code == 400
    assert response.data['code'] == 'invalid_timezone'


@pytest.mark.django_db
@pytest.mark.parametrize('limit', ['0', '21', 'abc', '-1', '2.5'])
def test_rejects_bad_limit(api_client, author, limit):
    response = _get(api_client, limit=limit)
    assert response.status_code == 400
    assert response.data['code'] == 'invalid_limit'


@pytest.mark.django_db
def test_empty_when_nothing_recorded(api_client, author):
    response = _get(api_client)
    assert response.status_code == 200
    assert response.data == {'timezone': 'Asia/Shanghai', 'items': []}


@pytest.mark.django_db
def test_only_own_records(api_client, author):
    _rec(UserFactory(), _at(29, 3), name='别人的')
    _rec(author, _at(29, 2), name='我的')
    names = [item['object_name'] for item in _get(api_client).data['items']]
    assert names == ['我的']


@pytest.mark.django_db
def test_days_follow_the_requested_timezone(api_client, author):
    card_id = uuid.uuid4()
    # 12-29 15:00 与 17:00 UTC：上海是 23:00 与次日 01:00，UTC 下同一天。
    _rec(author, _at(29, 15), object_id=card_id)
    _rec(author, _at(29, 17), object_id=card_id)

    shanghai = _get(api_client, tz='Asia/Shanghai').data['items']
    assert [item['date'] for item in shanghai] == ['2026-12-30', '2026-12-29']

    utc = _get(api_client, tz='UTC').data['items']
    assert [item['date'] for item in utc] == ['2026-12-29']
    assert utc[0]['latest_at'] == _at(29, 17)


@pytest.mark.django_db
def test_same_day_same_object_same_action_merge(api_client, author):
    card_id = uuid.uuid4()
    _rec(author, _at(29, 1), object_id=card_id, name='旧名')
    _rec(author, _at(29, 2), object_id=card_id, name='中名')
    _rec(author, _at(29, 3), object_id=card_id, name='新名')
    items = _get(api_client).data['items']
    assert len(items) == 1
    assert items[0]['object_name'] == '新名'
    assert items[0]['latest_at'] == _at(29, 3)
    assert items[0]['action'] == A.UPDATE
    assert items[0]['count'] is None


@pytest.mark.django_db
def test_ingest_counts_are_summed_within_a_day(api_client, author):
    article_id = uuid.uuid4()
    for hour, count in ((1, 2), (2, 1), (3, 3)):
        _rec(author, _at(29, hour), action=A.INGEST, object_type=T.ARTICLE,
             object_id=article_id, name='旧书店的第一个冬天', count=count)
    _rec(author, _at(28, 1), action=A.INGEST, object_type=T.ARTICLE,
         object_id=article_id, name='旧书店的第一个冬天', count=4)
    items = _get(api_client).data['items']
    assert [(item['date'], item['count']) for item in items] == [
        ('2026-12-29', 6), ('2026-12-28', 4),
    ]


@pytest.mark.django_db
def test_different_actions_or_objects_stay_separate(api_client, author):
    card_id = uuid.uuid4()
    _rec(author, _at(29, 1), action=A.CREATE, object_id=card_id)
    _rec(author, _at(29, 2), action=A.UPDATE, object_id=card_id)
    _rec(author, _at(29, 3), action=A.UPDATE, name='另一张')
    items = _get(api_client).data['items']
    assert [(item['action'], item['object_name']) for item in items] == [
        (A.UPDATE, '另一张'), (A.UPDATE, '沈知遥'), (A.CREATE, '沈知遥'),
    ]


@pytest.mark.django_db
def test_newest_first_with_default_and_explicit_limit(api_client, author):
    for hour in range(1, 8):
        _rec(author, _at(29, hour), name=f'卡{hour}')
    default = _get(api_client).data['items']
    assert [item['object_name'] for item in default] == ['卡7', '卡6', '卡5', '卡4']
    two = _get(api_client, limit='2').data['items']
    assert [item['object_name'] for item in two] == ['卡7', '卡6']
    everything = _get(api_client, limit='20').data['items']
    assert len(everything) == 7


@pytest.mark.django_db
def test_object_exists_reflects_current_objects(api_client, author):
    alive = BaseCardFactory(owner=author, name='还在')
    gone = BaseCardFactory(owner=author, name='删了')
    gone_id = gone.id
    gone.delete()
    foreign = BaseCardFactory(owner=UserFactory(), name='别人的卡')
    _rec(author, _at(29, 1), object_id=alive.id, name='还在')
    _rec(author, _at(29, 2), action=A.DELETE, object_id=gone_id, name='删了')
    _rec(author, _at(29, 3), object_id=foreign.id, name='同号的别人')
    items = {item['object_name']: item['object_exists'] for item in _get(api_client).data['items']}
    assert items == {'还在': True, '删了': False, '同号的别人': False}
    assert not BaseCard.objects.filter(pk=gone_id).exists()


@pytest.mark.django_db
def test_response_keys_are_camel_case(api_client, author):
    _rec(author, _at(29, 1))
    body = _get(api_client).json()
    assert set(body['items'][0]) == {
        'date', 'latestAt', 'action', 'objectType', 'objectId',
        'objectName', 'count', 'objectExists',
    }


@pytest.mark.django_db
def test_me_includes_registration_date(api_client, author):
    body = api_client.get('/api/auth/me/').json()
    assert body['dateJoined']
    assert datetime.fromisoformat(body['dateJoined'].replace('Z', '+00:00')) == author.date_joined

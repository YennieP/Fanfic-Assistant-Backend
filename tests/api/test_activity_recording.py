"""UX-007 H0b：用户自己的写操作成功后写活动记录。

覆盖：角色卡新建 / 修订 / 删除；AU 设定改动记为修订所属角色卡；关系与参与者；
上传文章；批量与单段入库（段数）；失败的请求不写记录；记录写失败不影响保存；
对象名截断；取值校验。
"""
import logging
import uuid

import pytest

from activity.models import ActivityRecord
from activity.recording import NAME_MAX, clip_name, record
from characters.models import AUMod, BaseCard, Relationship
from examples.models import Article, Fragment
from tests.factories import BaseCardFactory, UserFactory

A = ActivityRecord.Action
T = ActivityRecord.ObjectType


def _rows(user):
    return list(
        ActivityRecord.objects.filter(user=user)
        .order_by('created_at')
        .values_list('action', 'object_type', 'object_name', 'count')
    )


@pytest.fixture
def author(db, api_client):
    user = UserFactory()
    api_client.force_authenticate(user=user)
    return user


# ── 角色卡 ───────────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_character_create_update_delete_are_recorded(api_client, author):
    created = api_client.post('/api/characters/', {'name': '沈知遥'}, format='json')
    assert created.status_code == 201
    card_id = created.data['id']

    renamed = api_client.patch(f'/api/characters/{card_id}/', {'name': '沈知遥（改）'}, format='json')
    assert renamed.status_code == 200
    assert api_client.delete(f'/api/characters/{card_id}/').status_code == 204

    assert _rows(author) == [
        (A.CREATE, T.CHARACTER, '沈知遥', None),
        (A.UPDATE, T.CHARACTER, '沈知遥（改）', None),
        (A.DELETE, T.CHARACTER, '沈知遥（改）', None),
    ]
    assert {str(r.object_id) for r in ActivityRecord.objects.all()} == {card_id}
    assert not BaseCard.objects.filter(pk=card_id).exists()


@pytest.mark.django_db
def test_rejected_character_update_writes_nothing(api_client, author):
    card = BaseCardFactory(owner=author, name='沈知遥')
    response = api_client.patch(f'/api/characters/{card.id}/', {'name': '长' * 101}, format='json')
    assert response.status_code == 400
    assert _rows(author) == []


@pytest.mark.django_db
def test_other_users_card_is_not_recorded(api_client, author):
    other_card = BaseCardFactory(owner=UserFactory(), name='别人的角色')
    response = api_client.patch(f'/api/characters/{other_card.id}/', {'name': 'x'}, format='json')
    assert response.status_code == 404
    assert ActivityRecord.objects.count() == 0


# ── AU 设定：记为修订所属角色卡 ─────────────────────────────────────────────

@pytest.mark.django_db
def test_au_changes_are_recorded_as_card_updates(api_client, author):
    card = BaseCardFactory(owner=author, name='沈知遥')
    base = f'/api/characters/{card.id}/mods/'
    created = api_client.post(base, {'auName': '现代 AU'}, format='json')
    assert created.status_code == 201
    mod_id = created.data['id']
    assert api_client.patch(f'{base}{mod_id}/', {'auName': '现代 AU 2'}, format='json').status_code == 200
    assert api_client.delete(f'{base}{mod_id}/').status_code == 204

    assert _rows(author) == [(A.UPDATE, T.CHARACTER, '沈知遥', None)] * 3
    assert set(ActivityRecord.objects.values_list('object_id', flat=True)) == {card.id}
    assert not AUMod.objects.filter(pk=mod_id).exists()


# ── 关系与参与者 ─────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_relationship_lifecycle_uses_participant_names(api_client, author):
    first = BaseCardFactory(owner=author, name='沈知遥')
    second = BaseCardFactory(owner=author, name='陆衡')
    created = api_client.post(
        '/api/relationships/',
        {'overallTone': '旧识', 'participantIds': [str(first.id), str(second.id)]},
        format='json',
    )
    assert created.status_code == 201
    rel_id = created.data['id']
    order = [m['character_name'] for m in created.data['memberships']]
    expected_name = ' × '.join(order)
    assert set(order) == {'沈知遥', '陆衡'}

    assert api_client.patch(f'/api/relationships/{rel_id}/', {'overallTone': '宿敌'}, format='json').status_code == 200
    membership_id = created.data['memberships'][0]['id']
    member = api_client.patch(
        f'/api/relationships/{rel_id}/memberships/{membership_id}/',
        {'quickLabels': [{'text': '嘴硬'}]},
        format='json',
    )
    assert member.status_code == 200
    assert api_client.delete(f'/api/relationships/{rel_id}/').status_code == 204

    assert _rows(author) == [
        (A.CREATE, T.RELATIONSHIP, expected_name, None),
        (A.UPDATE, T.RELATIONSHIP, expected_name, None),
        (A.UPDATE, T.RELATIONSHIP, expected_name, None),
        (A.DELETE, T.RELATIONSHIP, expected_name, None),
    ]
    assert not Relationship.objects.filter(pk=rel_id).exists()


@pytest.mark.django_db
def test_long_relationship_name_is_clipped(api_client, author):
    cards = [BaseCardFactory(owner=author, name='名' * 100) for _ in range(3)]
    response = api_client.post(
        '/api/relationships/',
        {'participantIds': [str(c.id) for c in cards]},
        format='json',
    )
    assert response.status_code == 201
    name = ActivityRecord.objects.get().object_name
    assert len(name) == NAME_MAX
    assert name.endswith('…')


def test_clip_name_keeps_short_names():
    assert clip_name('  沈知遥 × 陆衡 ') == '沈知遥 × 陆衡'
    assert clip_name('长' * NAME_MAX) == '长' * NAME_MAX
    assert clip_name('长' * (NAME_MAX + 1)) == '长' * (NAME_MAX - 1) + '…'


# ── 文章：上传与入库 ─────────────────────────────────────────────────────────

def _article(user, title='旧书店的第一个冬天'):
    return Article.objects.create(
        owner=user, character=BaseCardFactory(owner=user), title=title, content='正文',
    )


def _fragment(article, order):
    return Fragment.objects.create(
        owner=article.owner, article=article, character=article.character,
        text=f'片段{order}', tags={'scene_type': '日常'}, order=order, fragment_type='story',
    )


@pytest.mark.django_db
def test_article_upload_is_recorded(api_client, author):
    card = BaseCardFactory(owner=author)
    response = api_client.post(
        '/api/examples/articles/',
        {'characterId': str(card.id), 'title': '旧书店', 'content': '正文'},
        format='json',
    )
    assert response.status_code == 201
    assert _rows(author) == [(A.UPLOAD, T.ARTICLE, '旧书店', None)]


@pytest.mark.django_db
def test_rejected_upload_writes_nothing(api_client, author):
    card = BaseCardFactory(owner=author)
    response = api_client.post(
        '/api/examples/articles/', {'characterId': str(card.id), 'content': '  '}, format='json',
    )
    assert response.status_code == 400
    assert _rows(author) == []


@pytest.mark.django_db
def test_batch_ingest_records_confirmed_count(api_client, make_user_with_key, monkeypatch):
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    article = _article(user)
    good, bad, also_good = (_fragment(article, i) for i in (1, 2, 3))

    calls = []

    def fake_embedding(text, api_key):
        calls.append(text)
        if len(calls) == 2:  # 按提交顺序，第二段向量化失败
            raise RuntimeError('boom')
        return [0.1] * 768

    monkeypatch.setattr('examples.views.get_embedding', fake_embedding)
    response = api_client.post(
        f'/api/examples/articles/{article.id}/confirm-selected/',
        {'fragmentIds': [str(good.id), str(bad.id), str(also_good.id)]},
        format='json',
    )
    assert response.status_code == 200
    assert response.data['confirmed'] == 2
    assert _rows(user) == [(A.INGEST, T.ARTICLE, '旧书店的第一个冬天', 2)]
    assert ActivityRecord.objects.get().object_id == article.id


@pytest.mark.django_db
def test_batch_ingest_with_nothing_confirmed_writes_nothing(api_client, make_user_with_key, monkeypatch):
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    article = _article(user)
    fragment = _fragment(article, 1)

    def failing_embedding(text, api_key):
        raise RuntimeError('boom')

    monkeypatch.setattr('examples.views.get_embedding', failing_embedding)
    response = api_client.post(
        f'/api/examples/articles/{article.id}/confirm-selected/',
        {'fragmentIds': [str(fragment.id)]},
        format='json',
    )
    assert response.status_code == 200
    assert response.data['confirmed'] == 0
    assert _rows(user) == []


@pytest.mark.django_db
def test_single_fragment_ingest_counts_one(api_client, make_user_with_key, monkeypatch):
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    article = _article(user)
    fragment = _fragment(article, 1)
    monkeypatch.setattr('examples.views.get_embedding', lambda text, api_key: [0.1] * 768)

    response = api_client.post(f'/api/examples/fragments/{fragment.id}/confirm/')
    assert response.status_code == 200
    assert _rows(user) == [(A.INGEST, T.ARTICLE, '旧书店的第一个冬天', 1)]


@pytest.mark.django_db
def test_failed_single_ingest_writes_nothing(api_client, make_user_with_key, monkeypatch):
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    fragment = _fragment(_article(user), 1)

    def failing_embedding(text, api_key):
        raise RuntimeError('boom')

    monkeypatch.setattr('examples.views.get_embedding', failing_embedding)
    response = api_client.post(f'/api/examples/fragments/{fragment.id}/confirm/')
    assert response.status_code == 500
    assert _rows(user) == []


# ── 记录写失败不影响保存 ─────────────────────────────────────────────────────

@pytest.mark.django_db
def test_record_failure_does_not_fail_the_save(api_client, author, monkeypatch, caplog):
    card = BaseCardFactory(owner=author, name='沈知遥')

    def broken_create(*args, **kwargs):
        raise RuntimeError('activity table unavailable')

    monkeypatch.setattr(ActivityRecord.objects, 'create', broken_create)
    with caplog.at_level(logging.ERROR, logger='activity.recording'):
        response = api_client.patch(f'/api/characters/{card.id}/', {'name': '新名字'}, format='json')

    assert response.status_code == 200
    card.refresh_from_db()
    assert card.name == '新名字'
    assert ActivityRecord.objects.count() == 0
    assert 'activity record failed action=update object_type=character' in caplog.text


# ── 取值校验 ─────────────────────────────────────────────────────────────────

@pytest.mark.django_db
@pytest.mark.parametrize(
    'action, object_type, count',
    [
        ('rename', T.CHARACTER, None),
        (A.CREATE, 'workbench', None),
        (A.UPDATE, T.CHARACTER, 3),
        (A.INGEST, T.ARTICLE, -1),
    ],
)
def test_record_rejects_invalid_values(action, object_type, count):
    user = UserFactory()
    with pytest.raises(ValueError):
        record(user, action, object_type, uuid.uuid4(), '名字', count=count)
    assert ActivityRecord.objects.count() == 0


# ── 取不到关系名时跳过记录，保存仍然成功（复审 N4） ───────────────────────

@pytest.mark.django_db
def test_relationship_name_failure_skips_record_but_keeps_save(api_client, author, monkeypatch, caplog):
    first = BaseCardFactory(owner=author, name='沈知遥')
    second = BaseCardFactory(owner=author, name='陆衡')
    rel = Relationship.objects.create(owner=author, overall_tone='旧识')
    rel.memberships.create(character=first)
    rel.memberships.create(character=second)

    def broken_names(relationship):
        raise RuntimeError('membership query failed')

    monkeypatch.setattr('activity.recording._participant_names', broken_names)
    with caplog.at_level(logging.ERROR, logger='activity.recording'):
        response = api_client.patch(f'/api/relationships/{rel.id}/', {'overallTone': '宿敌'}, format='json')
        deleted = api_client.delete(f'/api/relationships/{rel.id}/')

    assert response.status_code == 200
    assert deleted.status_code == 204
    assert not Relationship.objects.filter(pk=rel.id).exists()
    assert ActivityRecord.objects.count() == 0
    assert 'activity relationship name failed' in caplog.text
    assert 'activity record skipped without a name action=update object_type=relationship' in caplog.text

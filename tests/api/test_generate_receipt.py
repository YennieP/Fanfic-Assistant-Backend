"""EVAL-007 第 3b 步：生成结束时在 SSE done 事件里签发回执（方案 §4.1）。"""

import hashlib
import logging
from types import SimpleNamespace

import pytest
from django.urls import reverse

from characters.effective_context import build_effective_character_context
from characters.models import AUMod, Relationship, RelationshipMembership
from generation.providers.catalog import get_provider_definition
from generation.receipts import load_receipt
from generation.requirements import build_requirement_list
from tests.api.test_generate_stream import _parse_sse
from tests.factories import BaseCardFactory
from tests.fakes import FakeProvider


def _use_provider(monkeypatch, provider, name='gemini'):
    monkeypatch.setattr(
        'generation.views.resolve_active_provider',
        lambda _user: SimpleNamespace(name=name, instance=provider),
    )


def _post(api_client, payload):
    response = api_client.post(reverse('generate-stream'), data=payload, format='json')
    assert response.status_code == 200
    return _parse_sse(response)


@pytest.mark.django_db
def test_done_event_carries_a_signed_receipt_of_what_generation_used(
    api_client, make_user_with_key, monkeypatch,
):
    _use_provider(monkeypatch, FakeProvider(chunks=['  第一行\r\n', '第二', '行😀 \n']))
    user = make_user_with_key(provider='gemini')
    character = BaseCardFactory(
        owner=user,
        quick_labels=[{'id': 'q1', 'content': '冷静'}],
        forbidden_behaviors=[{'id': 'f1', 'content': '背叛同伴'}],
    )
    partner = BaseCardFactory(owner=user)
    au = AUMod.objects.create(character=character, au_name='校园', setting='私立高中')
    relationship = Relationship.objects.create(owner=user, overall_tone='默契')
    RelationshipMembership.objects.create(
        relationship=relationship, character=character,
        nicknames_for_others=[{'calls': partner.name, 'as': ['阿照']}],
    )
    RelationshipMembership.objects.create(relationship=relationship, character=partner)
    api_client.force_authenticate(user=user)

    scene = {
        'location': '天台',
        'intent': '和解',
        'secondaryCharacters': [],
        'desiredLength': 'medium',
        'tone': '',
        'unrelatedField': '不进回执',
    }
    events = _post(api_client, {
        'characterId': str(character.id),
        'auModId': str(au.id),
        'sceneInput': scene,
        'outputLanguage': 'en',
        'activeRelationshipIds': [str(relationship.id)],
    })

    done = events[-1]
    assert done['type'] == 'done'
    assert isinstance(done['receipt'], str)
    payload = load_receipt(done['receipt'])

    expected_scene = {'location': '天台', 'intent': '和解', 'desired_length': 'medium'}
    assert {key: value for key, value in payload.items() if key not in ('req_fp', 'text_fp')} == {
        'v': 1,
        'gid': done['generationId'],
        'cid': str(character.id),
        'au': str(au.id),
        'rels': done['activeRelationships'],
        'scene': expected_scene,
        'lang': 'en',
        'prov': 'gemini',
        'model': get_provider_definition('gemini').model,
        'req_v': 1,
    }
    assert done['activeRelationships'] == [str(relationship.id)]

    # 正文指纹：chunk 拼接、换行统一为 \n、去首尾空白
    assert payload['text_fp'] == hashlib.sha256('第一行\n第二行😀'.encode()).hexdigest()

    # 用回执里的字段重建要求清单，与生成时的指纹相同（评估端依赖这一点）
    rebuilt = build_requirement_list(
        character, au,
        build_effective_character_context(character, au, payload['rels']),
        payload['scene'], payload['lang'],
    )
    assert payload['req_fp'] == rebuilt.fingerprint()
    assert ['card|forbidden_behaviors|id:f1', rebuilt.first('card', 'forbidden_behaviors').content_hash] in payload['req_fp']


@pytest.mark.django_db
def test_receipt_records_no_au_when_the_au_belongs_to_another_character(
    api_client, make_user_with_key, monkeypatch,
):
    _use_provider(monkeypatch, FakeProvider(chunks=['正文']))
    user = make_user_with_key(provider='gemini')
    character = BaseCardFactory(owner=user)
    other = BaseCardFactory(owner=user)
    foreign_au = AUMod.objects.create(character=other, au_name='别人的 AU')
    api_client.force_authenticate(user=user)

    events = _post(api_client, {
        'character_id': str(character.id),
        'au_mod_id': str(foreign_au.id),
        'scene_input': {'location': '咖啡馆', 'intent': '见面'},
    })

    payload = load_receipt(events[-1]['receipt'])
    assert payload['au'] is None
    assert payload['rels'] == []
    assert payload['lang'] == 'zh'


@pytest.mark.django_db
def test_signing_failure_sends_done_with_null_receipt_and_logs_only_the_type(
    api_client, make_user_with_key, monkeypatch, caplog,
):
    _use_provider(monkeypatch, FakeProvider(chunks=['正文']))

    def broken(_payload):
        raise RuntimeError('secret detail that must not be logged')

    monkeypatch.setattr('generation.views.sign_receipt', broken)
    user = make_user_with_key(provider='gemini')
    character = BaseCardFactory(owner=user)
    api_client.force_authenticate(user=user)

    with caplog.at_level(logging.WARNING, logger='generation.views'):
        events = _post(api_client, {
            'character_id': str(character.id),
            'scene_input': {'location': '咖啡馆', 'intent': '见面'},
        })

    assert [event['type'] for event in events] == ['chunk', 'done']
    assert 'receipt' in events[-1]
    assert events[-1]['receipt'] is None
    assert events[-1]['generationId']
    assert 'Generation receipt signing failed type=RuntimeError' in caplog.text
    assert 'secret detail' not in caplog.text


@pytest.mark.django_db
def test_provider_error_still_sends_no_done_and_no_receipt(
    api_client, make_user_with_key, monkeypatch,
):
    from generation.providers.base import ProviderError

    _use_provider(monkeypatch, FakeProvider(error=ProviderError('x', code='provider_quota_exceeded')))
    user = make_user_with_key(provider='gemini')
    character = BaseCardFactory(owner=user)
    api_client.force_authenticate(user=user)

    events = _post(api_client, {
        'character_id': str(character.id),
        'scene_input': {'location': '咖啡馆', 'intent': '见面'},
    })

    assert events == [{'type': 'error', 'code': 'provider_quota_exceeded'}]

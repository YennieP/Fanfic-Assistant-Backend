from types import SimpleNamespace

import pytest

from characters.models import BaseCard
from generation.providers.base import ProviderError
from logs.models import LlmCallLog
from tests.factories import BaseCardFactory
from tests.fakes import FakeProvider


def _translation_url(canonical_id):
    return f'/api/characters/{canonical_id}/translate/'


@pytest.mark.django_db
def test_translation_requires_authentication(api_client):
    response = api_client.post(
        _translation_url('00000000-0000-0000-0000-000000000001'),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 401
    assert response.data['code'] == 'unauthorized'
    assert not LlmCallLog.objects.exists()


@pytest.mark.django_db
def test_translation_missing_or_unowned_source_uses_standard_error_contract(
    api_client, make_user_with_key, monkeypatch,
):
    user = make_user_with_key()
    other_users_card = BaseCardFactory(language='zh')
    api_client.force_authenticate(user=user)

    def fail_if_resolved(_user):
        raise AssertionError('provider must not be resolved before source ownership')

    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        fail_if_resolved,
    )

    response = api_client.post(
        _translation_url(other_users_card.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 404
    assert response.data == {
        'code': 'character_not_found',
        'detail': '未找到 zh 版本的角色卡',
    }
    assert BaseCard.objects.count() == 1
    assert not LlmCallLog.objects.exists()


@pytest.mark.django_db
def test_translation_empty_result_uses_standard_error_contract_without_creating_card(
    api_client, make_user_with_key, monkeypatch,
):
    provider = FakeProvider(complete_text='')
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(owner=user, language='zh')
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 500
    assert response.data == {
        'code': 'translation_result_invalid',
        'detail': '翻译返回为空，请重试',
    }
    assert BaseCard.objects.count() == 1


@pytest.mark.django_db
def test_translation_non_object_result_uses_standard_error_contract_without_creating_card(
    api_client, make_user_with_key, monkeypatch,
):
    provider = FakeProvider(complete_text='[]')
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(owner=user, language='zh')
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 500
    assert response.data == {
        'code': 'translation_result_invalid',
        'detail': '翻译结果格式异常，请重试',
    }
    assert BaseCard.objects.count() == 1


@pytest.mark.django_db
def test_translation_empty_field_selection_keeps_success_shape_without_calling_provider(
    api_client, make_user_with_key, monkeypatch,
):
    provider = FakeProvider()
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(owner=user, language='zh')
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': []},
        format='json',
    )

    assert response.status_code == 200
    assert response.data == {'translations': {}}
    assert provider.complete_calls == []
    assert BaseCard.objects.count() == 1
    assert not LlmCallLog.objects.exists()


@pytest.mark.django_db
def test_translation_success_is_preview_only_and_reattaches_existing_ids(
    api_client, make_user_with_key, monkeypatch,
):
    provider = FakeProvider(
        complete_text=(
            '{"coreValues": [{"content": "Courage"}], '
            '"unknownField": "ignored"}'
        ),
    )
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(
        owner=user,
        language='zh',
        core_values=[{'id': 'value-1', 'content': '勇气'}],
    )
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={
            'sourceLang': 'zh',
            'targetLang': 'en',
            'fields': ['coreValues'],
        },
        format='json',
    )

    assert response.status_code == 200
    assert response.data == {
        'translations': {
            'coreValues': [{'id': 'value-1', 'content': 'Courage'}],
        },
    }
    assert BaseCard.objects.count() == 1
    assert provider.complete_calls[0].options.response_format == 'json'
    assert provider.complete_calls[0].options.reasoning_effort == 'low'


@pytest.mark.django_db
def test_translation_keeps_item_sources_out_of_the_prompt_and_puts_them_back(
    api_client, make_user_with_key, monkeypatch,
):
    material_source = {
        'kind': 'material',
        'title': '示例素材标题甲',
        'refs': [{'id': 'entry-7', 'start': 61.5}, {'id': 'entry-9', 'start': None}],
    }
    provider = FakeProvider(
        complete_text=(
            '{"coreValues": ['
            '{"content": "Courage", "source": {"kind": "ai"}}, '
            '{"content": "Honesty"}, '
            '{"content": "Patience", "id": "made-up"}'
            '], '
            '"emotionalTriggers": [{"trigger": "Praised", "reaction": "Changes the subject"}]}'
        ),
    )
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(
        owner=user,
        language='zh',
        core_values=[
            {'id': 'value-1', 'content': '勇气', 'source': material_source},
            {'id': 'value-2', 'content': '诚实'},
            {'content': '耐心', 'source': {'kind': 'pasted'}},
        ],
        emotional_triggers=[
            {'id': 'trigger-1', 'trigger': '被夸', 'reaction': '转移话题', 'source': {'kind': 'ai'}},
        ],
    )
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['coreValues', 'emotionalTriggers']},
        format='json',
    )

    assert response.status_code == 200
    prompt = provider.complete_calls[0].user_prompt
    for leaked in ('source', '示例素材标题甲', 'entry-7', 'pasted', 'value-1', 'trigger-1'):
        assert leaked not in prompt
    assert '勇气' in prompt and '被夸' in prompt
    assert response.data == {
        'translations': {
            'coreValues': [
                {'id': 'value-1', 'content': 'Courage', 'source': material_source},
                {'id': 'value-2', 'content': 'Honesty'},
                {'content': 'Patience', 'source': {'kind': 'pasted'}},
            ],
            'emotionalTriggers': [
                {'id': 'trigger-1', 'trigger': 'Praised', 'reaction': 'Changes the subject', 'source': {'kind': 'ai'}},
            ],
        },
    }
    assert BaseCard.objects.count() == 1


@pytest.mark.django_db
def test_translation_provider_error_keeps_global_safe_contract_and_no_card_write(
    api_client, make_user_with_key, monkeypatch,
):
    provider = FakeProvider(error=ProviderError(
        'safe provider message',
        code='provider_temporarily_unavailable',
        http_status=503,
    ))
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(owner=user, language='zh')
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 503
    assert response.data == {
        'code': 'provider_temporarily_unavailable',
        'detail': 'safe provider message',
    }
    assert BaseCard.objects.count() == 1
    log = LlmCallLog.objects.get(feature='character_translate')
    assert log.status == LlmCallLog.Status.ERROR
    assert log.error_message == 'provider_temporarily_unavailable'


@pytest.mark.django_db
def test_translation_unexpected_provider_exception_keeps_safe_generation_error(
    api_client, make_user_with_key, monkeypatch,
):
    vendor_marker = 'vendor-private-translation-response'
    provider = FakeProvider(error=RuntimeError(vendor_marker))
    monkeypatch.setattr(
        'characters.translate.resolve_active_provider',
        lambda _user: SimpleNamespace(instance=provider),
    )
    user = make_user_with_key()
    character = BaseCardFactory(owner=user, language='zh')
    api_client.force_authenticate(user=user)

    response = api_client.post(
        _translation_url(character.canonical_id),
        data={'sourceLang': 'zh', 'targetLang': 'en', 'fields': ['name']},
        format='json',
    )

    assert response.status_code == 500
    assert response.data == {
        'code': 'generation_failed',
        'detail': '翻译调用失败，请稍后重试',
    }
    assert vendor_marker not in str(response.data)
    assert BaseCard.objects.count() == 1
    log = LlmCallLog.objects.get(feature='character_translate')
    assert log.status == LlmCallLog.Status.ERROR
    assert log.error_message == 'generation_failed'

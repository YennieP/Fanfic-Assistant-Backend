"""Anthropic 写作流式生成：输出上限与结束原因。

只用假的 SDK 客户端，不触达真实 API。截断（stop_reason=max_tokens）必须以
`generation_truncated` 错误结束，不能当作完整正文发 done；安全拒答以
`generation_failed` 结束；正常结束照旧发用量。
"""
import json
from types import SimpleNamespace

import pytest
from django.urls import reverse

from generation.providers.anthropic import AnthropicProvider
from generation.providers.base import ProviderError, UsageInfo
from logs.models import LlmCallLog
from tests.factories import BaseCardFactory


class _FakeStream:
    def __init__(self, chunks, stop_reason):
        self.text_stream = iter(chunks)
        self._stop_reason = stop_reason

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get_final_message(self):
        return SimpleNamespace(
            stop_reason=self._stop_reason,
            usage=SimpleNamespace(input_tokens=11, output_tokens=22),
        )


class _FakeMessages:
    def __init__(self, chunks, stop_reason):
        self.chunks = chunks
        self.stop_reason = stop_reason
        self.calls = []

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeStream(self.chunks, self.stop_reason)


def _install_fake_sdk(monkeypatch, *, chunks=('first', 'second'), stop_reason='end_turn'):
    messages = _FakeMessages(list(chunks), stop_reason)
    monkeypatch.setattr(
        'generation.providers.anthropic.anthropic_sdk.Anthropic',
        lambda api_key, **_kwargs: SimpleNamespace(messages=messages),
    )
    return messages


def test_stream_requests_4000_output_tokens(monkeypatch):
    messages = _install_fake_sdk(monkeypatch)

    list(AnthropicProvider('key').stream('system', 'user'))

    assert len(messages.calls) == 1
    assert messages.calls[0]['max_tokens'] == 4000


@pytest.mark.parametrize('stop_reason', ['end_turn', 'stop_sequence', None])
def test_complete_stream_yields_text_then_usage(monkeypatch, stop_reason):
    _install_fake_sdk(monkeypatch, stop_reason=stop_reason)

    items = list(AnthropicProvider('key').stream('system', 'user'))

    assert items[:2] == ['first', 'second']
    assert items[2] == UsageInfo(
        model=AnthropicProvider.MODEL, prompt_tokens=11, completion_tokens=22,
    )


def test_max_tokens_stop_is_reported_as_truncated(monkeypatch, caplog):
    messages = _install_fake_sdk(monkeypatch, stop_reason='max_tokens')

    stream = AnthropicProvider('key').stream('system', 'user')
    assert next(stream) == 'first'
    assert next(stream) == 'second'
    with pytest.raises(ProviderError) as exc_info:
        next(stream)

    assert exc_info.value.code == 'generation_truncated'
    # 已经输出过正文，不能重试重放。
    assert len(messages.calls) == 1
    # 日志只记结束原因和 token 数，不记正文。
    assert 'max_tokens' in caplog.text
    assert 'first' not in caplog.text


def test_refusal_stop_is_reported_as_generation_failed(monkeypatch):
    _install_fake_sdk(monkeypatch, chunks=['partial'], stop_reason='refusal')

    stream = AnthropicProvider('key').stream('system', 'user')
    assert next(stream) == 'partial'
    with pytest.raises(ProviderError) as exc_info:
        next(stream)

    assert exc_info.value.code == 'generation_failed'


def _parse_sse(response):
    body = b''.join(response.streaming_content).decode('utf-8')
    return [
        json.loads(line[len('data:'):].strip())
        for line in body.splitlines()
        if line.strip().startswith('data:')
    ]


@pytest.mark.django_db
def test_truncated_generation_ends_with_error_not_done(
    api_client, make_user_with_key, monkeypatch,
):
    _install_fake_sdk(monkeypatch, chunks=['前半段', '正文'], stop_reason='max_tokens')
    monkeypatch.setattr(
        'generation.views.resolve_active_provider',
        lambda _user: SimpleNamespace(name='anthropic', instance=AnthropicProvider('key')),
    )
    user = make_user_with_key(provider='anthropic')
    character = BaseCardFactory(owner=user)
    api_client.force_authenticate(user=user)

    response = api_client.post(
        reverse('generate-stream'),
        data={
            'character_id': str(character.id),
            'scene_input': {'location': 'cafe', 'intent': 'meet', 'desired_length': 'long'},
        },
        format='json',
    )
    events = _parse_sse(response)

    # 已输出的正文照常送达，前端据此显示“未完成 · N 字”。
    assert [e['content'] for e in events if e['type'] == 'chunk'] == ['前半段', '正文']
    assert events[-1] == {'type': 'error', 'code': 'generation_truncated'}
    assert not any(e['type'] == 'done' for e in events)
    log = LlmCallLog.objects.get(feature='character_generate')
    assert log.status == LlmCallLog.Status.ERROR
    assert log.error_message == 'generation_truncated'

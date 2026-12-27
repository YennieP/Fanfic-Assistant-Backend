import json
import uuid
import time
import logging
from django.http import StreamingHttpResponse
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from django.core.cache import cache

from characters.effective_context import build_effective_character_context
from characters.models import BaseCard, AUMod
from users.encryption import decrypt_key
from .prompt import build_prompt_with_requirements
from .providers.catalog import get_provider_definition
from .receipts import build_receipt_payload, sign_receipt
from .provider_service import resolve_active_provider, resolve_provider
from .providers.base import ProviderError, close_provider_resource
from logs.decorators import log_llm_call
from logs.context import request_id_var
from users.models import UserProviderKey


logger = logging.getLogger(__name__)


def _is_rate_limited(user_id: int, rate: int = 10, period: int = 60) -> bool:
    key = f'ratelimit:generate:{user_id}'
    count = cache.get(key, 0)
    if count >= rate:
        return True
    cache.set(key, count + 1, timeout=period)
    return False


def _log_vector_search(
    user,
    generation_id,
    character_id,
    query_text: str,
    top_k: int,
    results: list,
    latency_ms: int,
) -> None:
    """
    写入 VectorSearchLog，静默失败不影响主流程。

    top_similarity 暂存 None（优化期补全）：
    需要传入 query_embedding 才能精确计算，当前 ablation study
    只需 result_count / style_injected 即可支撑分析。
    见 ToDo.md「VectorSearchLog top_similarity 分析」。
    """
    try:
        from logs.models import VectorSearchLog
        from logs.context import request_id_var

        request_id = request_id_var.get(None)

        VectorSearchLog.objects.create(
            user=user,
            generation_id=generation_id,
            request_id=request_id,
            feature='style_retrieval',
            character_id=character_id,
            query_text=query_text,
            top_k=top_k,
            result_count=len(results),
            top_similarity=None,
            latency_ms=latency_ms,
            style_injected=len(results) > 0,
        )
    except Exception:
        logger.warning('VectorSearchLog write failed, ignoring', exc_info=True)


def _get_style_fragments(
    character: BaseCard,
    scene_input: dict,
    user,
    provider_name: str,
    generation_id,
    limit: int = 5,
) -> list:
    """
    从 pgvector 检索与当前场景最相似的风格示例片段。
    limit 默认 5（支持候选面板）；注入时取 top-1，其余作为候选展示。
    """
    if provider_name not in ('gemini', 'groq', 'cerebras', 'openrouter'):
        return []

    try:
        from examples.models import Fragment
        from examples.embedding import get_embedding, scene_to_text
        from pgvector.django import CosineDistance

        if not Fragment.objects.filter(
            owner=user, character=character, is_confirmed=True,
        ).exists():
            return []

        key_obj = UserProviderKey.objects.get(user=user, provider='gemini')
        api_key = decrypt_key(key_obj.api_key_encrypted)
        scene_text = scene_to_text(scene_input)
        if not scene_text.strip():
            return []

        query_embedding = get_embedding(scene_text, api_key)

        t_start = time.monotonic()
        results = list(
            Fragment.objects.filter(
                owner=user,
                character=character,
                is_confirmed=True,
                embedding__isnull=False,
            ).order_by(
                CosineDistance('embedding', query_embedding)
            )[:limit]
        )
        latency_ms = int((time.monotonic() - t_start) * 1000)

        # 记录检索日志，静默失败
        _log_vector_search(
            user=user,
            generation_id=generation_id,
            character_id=character.id,
            query_text=scene_text,
            top_k=limit,
            results=results,
            latency_ms=latency_ms,
        )

        return results

    except Exception as e:
        logger.error(
            'Style fragment retrieval failed type=%s; proceeding without injection',
            type(e).__name__,
        )
        return []


def _get_fragment_by_id(fragment_id: str, user) -> object | None:
    """候选面板切换：按 ID 直接获取指定片段，跳过相似度检索。"""
    try:
        from examples.models import Fragment
        return Fragment.objects.get(id=fragment_id, owner=user, is_confirmed=True)
    except Exception:
        return None


def _fragment_preview(fragment, max_len: int = 120) -> str:
    text = fragment.text or ''
    if len(text) <= max_len:
        return text
    return text[:max_len].rstrip() + '…'


def _fragment_to_candidate(fragment) -> dict:
    """
    将 Fragment 对象转为候选面板所需的数据结构。
    tags 以原始 snake_case 格式输出（SSE 不经过 camelCase 中间件）。
    前端从中提取 scene_type / emotion / target_type / speech_intent 等维度展示。
    """
    return {
        'fragmentId': str(fragment.id),
        'preview': _fragment_preview(fragment),
        'tags': fragment.tags or {},
    }


class GenerateStreamView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if _is_rate_limited(request.user.id):
            return StreamingHttpResponse(
                _error_stream('rate_limited'),
                content_type='text/event-stream',
            )

        provider_override = (
            request.data.get('provider_override')
            or request.data.get('providerOverride')
        )

        try:
            resolved_provider = (
                resolve_provider(request.user, provider_override)
                if provider_override
                else resolve_active_provider(request.user)
            )
        except ProviderError as exc:
            return StreamingHttpResponse(
                _error_stream(exc.code),
                content_type='text/event-stream',
            )

        character_id = request.data.get('character_id')
        au_mod_id = request.data.get('au_mod_id')
        scene_input = request.data.get('scene_input', {})
        # 兜底同时支持 snake_case 和 camelCase（取决于 DRF parser 配置）
        output_language = request.data.get('output_language') or request.data.get('outputLanguage', 'zh')
        active_relationship_ids = request.data.get('active_relationship_ids', [])
        resolved_relationship_ids = (
            request.data.get('resolved_relationship_ids') or []
            if 'resolved_relationship_ids' in request.data
            else None
        )
        forced_fragment_id = request.data.get('forced_fragment_id')

        if not character_id:
            return StreamingHttpResponse(_error_stream('validation_error'), content_type='text/event-stream')
        if not scene_input.get('location') or not scene_input.get('intent'):
            return StreamingHttpResponse(_error_stream('validation_error'), content_type='text/event-stream')

        try:
            character = BaseCard.objects.get(id=character_id, owner=request.user)
        except BaseCard.DoesNotExist:
            return StreamingHttpResponse(_error_stream('character_not_found'), content_type='text/event-stream')

        au_mod = None
        if au_mod_id:
            try:
                au_mod = AUMod.objects.get(id=au_mod_id, character=character)
            except AUMod.DoesNotExist:
                pass

        provider = resolved_provider.instance

        # generation_id 在 stream 开始前生成，供 VectorSearchLog 关联使用
        generation_id = uuid.uuid4()

        # ── 候选面板逻辑 ──────────────────────────────────────────────────────
        all_candidates = _get_style_fragments(
            character, scene_input, request.user, resolved_provider.name,
            generation_id=generation_id, limit=5,
        )

        if forced_fragment_id:
            forced = _get_fragment_by_id(forced_fragment_id, request.user)
            style_fragments = [forced] if forced else all_candidates[:1]
        else:
            style_fragments = all_candidates[:1]
        # ── 候选面板逻辑结束 ──────────────────────────────────────────────────

        effective_context = build_effective_character_context(
            character,
            au_mod,
            active_relationship_ids,
            resolved_relationship_ids,
        )

        system_prompt, user_prompt, requirements = build_prompt_with_requirements(
            character, au_mod, scene_input, style_fragments,
            output_language=output_language,
            effective_context=effective_context,
        )

        # 中间件会在 StreamingHttpResponse 返回后 reset ContextVar，而真正的
        # provider 调用发生在后续迭代阶段，所以必须在这里显式捕获。
        stream_request_id = (
            getattr(request, 'request_id', None)
            or request_id_var.get(None)
        )

        @log_llm_call(feature='character_generate', sync=True)
        def _get_stream(user=None, generation_id=None, request_id=None):
            return provider.stream(system_prompt, user_prompt)

        def event_stream():
            stream = None
            try:
                stream = _get_stream(
                    user=request.user,
                    generation_id=generation_id,
                    request_id=stream_request_id,
                )
                chunks = []
                for chunk in stream:
                    chunks.append(chunk)
                    data = json.dumps({'type': 'chunk', 'content': chunk}, ensure_ascii=False)
                    yield f'data: {data}\n\n'

                receipt = _issue_receipt(
                    generation_id=generation_id,
                    character_id=character.id,
                    au_mod_id=au_mod.id if au_mod else None,
                    relationship_ids=effective_context.active_relationship_ids,
                    scene_input=scene_input,
                    requirements=requirements,
                    resolved_provider=resolved_provider,
                    text=''.join(chunks),
                )

                done_data = json.dumps({
                    'type': 'done',
                    'generationId': str(generation_id),
                    'styleInjected': len(style_fragments) > 0,
                    'styleFragmentCount': len(style_fragments),
                    'activeRelationships': list(effective_context.active_relationship_ids),
                    'currentFragmentId': str(style_fragments[0].id) if style_fragments else None,
                    # 包含 tags 供前端提取 scene_type / emotion 等维度展示
                    'candidates': [_fragment_to_candidate(f) for f in all_candidates],
                    # EVAL-007：签名回执，评估时据此核对；签发失败为 null，不影响生成。
                    'receipt': receipt,
                })
                yield f'data: {done_data}\n\n'
            except ProviderError as e:
                # 预期内的业务错误（Key 无效、配额耗尽等）
                # code 由前端通过 i18n 表映射为对应语言的文案，message 仅用于服务端日志
                logger.warning('Provider business error [%s]: %s', e.code, e)
                data = json.dumps({'type': 'error', 'code': e.code}, ensure_ascii=False)
                yield f'data: {data}\n\n'
            except Exception as e:
                # Provider SDK 的响应正文可能包含请求或用户标识；这里只记录异常类型。
                logger.error(
                    'LLM streaming unexpected error type=%s',
                    type(e).__name__,
                )
                data = json.dumps({'type': 'error', 'code': 'generation_failed'}, ensure_ascii=False)
                yield f'data: {data}\n\n'
            finally:
                close_provider_resource(stream)

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response


def _issue_receipt(*, resolved_provider, **fields) -> str | None:
    """签发生成回执。任何异常都只记异常类型并返回 None，不能让生成失败。"""
    try:
        definition = (
            getattr(resolved_provider, 'definition', None)
            or get_provider_definition(resolved_provider.name)
        )
        payload = build_receipt_payload(
            provider=resolved_provider.name,
            model=definition.model if definition else '',
            **fields,
        )
        return sign_receipt(payload)
    except Exception as exc:
        logger.warning('Generation receipt signing failed type=%s', type(exc).__name__)
        return None


def _error_stream(code: str):
    """Yield a single SSE error event with a machine-readable code.
    Frontend maps code → i18n display text via t.writing.generationErrors[code].
    """
    data = json.dumps({'type': 'error', 'code': code}, ensure_ascii=False)
    yield f'data: {data}\n\n'

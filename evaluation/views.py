import logging
import uuid

from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.rate_limit import is_rate_limited
from generation.diagnostics import response_character_count
from generation.provider_service import resolve_active_provider
from generation.providers.base import CompletionOptions, ProviderError
from generation.requirements import DIM_CHARACTER
from logs.decorators import log_llm_call
from logs.models import LlmCallLog
from .judging import JudgeOutputInvalid, parse_judge_output
from .models import ConsistencyScore
from .plan import (
    EvaluationRejected,
    build_legacy_plan,
    build_verified_plan,
    parse_generation_id,
    read_receipt,
    relationship_participants,
)
from .prompt import JUDGE_PROMPT_VERSION, build_judge_prompt, judge_max_tokens
from .scoring import compose_reasoning, score_evaluation

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
JUDGE_RAW_OUTPUT_LIMIT = 20000
_TRUNCATED_FINISH_REASONS = {'length', 'max_tokens'}


def _error(code: str, detail: str, status: int) -> Response:
    return Response({'code': code, 'detail': detail}, status=status)


def _legacy_unavailable() -> Response:
    # 旧前端分不清“0 分”和“未评估”，旧评分标准里 0 分是“完全崩人设”，所以不返回 0 分（方案 §4.3）
    return _error(
        'legacy_evaluation_unavailable',
        '角色卡没有可核对的设定，或角色言行这次无法评估；请补充角色卡或更新页面后重试',
        422,
    )


def _references(plan, participants, resolved_provider) -> dict:
    priority = {rel_id: index for index, rel_id in enumerate(plan.requirements.relationship_order, 1)}
    return {
        'character': {'id': str(plan.character.id), 'name': plan.character.name},
        'au': (
            {'id': str(plan.au_mod.id), 'name': plan.au_mod.au_name}
            if plan.au_mod is not None else None
        ),
        'relationships': [
            {**entry, 'priority': priority.get(entry['id'])} for entry in participants
        ],
        'scene': plan.scene,
        'output_language': plan.output_language if plan.language_known else None,
        'generation': {'provider': plan.generation_provider, 'model': plan.generation_model},
        'judge': {
            'provider': getattr(resolved_provider, 'name', None),
            'model': resolved_provider.definition.model,
        },
    }


def _planned_requirements(plan) -> list[dict]:
    return [
        {
            **planned.requirement.as_dict(),
            'judge': planned.judge,
            'scorable': planned.scorable,
            'reason': planned.reason,
        }
        for planned in plan.items
    ]


class EvaluateView(APIView):
    """
    POST /api/evaluation/score/

    EVAL-007 逐条核对。有生成回执时按回执重建生成时的要求清单并核对正文（已校验）；
    没有回执、回执签发失败或版本不认识时沿用请求字段（旧路径，未校验）。
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if is_rate_limited('evaluate', request.user.id):
            return _error('rate_limited', '评估请求过于频繁，请稍后再试', 429)

        data = request.data
        submitted = data.get('generated_text')
        generated_text = submitted if isinstance(submitted, str) else ''
        if not data.get('generation_id') or not generated_text.strip():
            return _error('missing_required_fields', '缺少必填参数', 400)

        try:
            generation_id = parse_generation_id(data.get('generation_id'))
            legacy_path, payload = read_receipt(data, generation_id, generated_text)
            if payload is None and not data.get('character_id'):
                return _error('missing_required_fields', '缺少必填参数', 400)

            generation_log = (
                LlmCallLog.objects
                .filter(
                    generation_id=generation_id,
                    user=request.user,
                    feature='character_generate',
                    status=LlmCallLog.Status.SUCCESS,
                )
                .order_by('-created_at')
                .first()
            )
            if generation_log is None:
                return _error('generation_not_found', '生成记录不存在', 404)

            if payload is not None:
                plan = build_verified_plan(request.user, payload, data.get('au_mod_id'))
            else:
                plan = build_legacy_plan(request.user, legacy_path, data, generation_log)
        except EvaluationRejected as exc:
            return _error(exc.code, exc.detail, exc.status)

        new_client = bool(data.get('client_contract'))
        character_judgeable = any(
            item.judge and item.scorable and item.requirement.dimension == DIM_CHARACTER
            for item in plan.items
        )
        if not new_client and not character_judgeable:
            return _legacy_unavailable()
        judged = [item for item in plan.items if item.judge]
        if not judged:
            return _error('nothing_to_evaluate', '这次生成没有可交给评分模型核对的要求', 422)

        resolved_provider = resolve_active_provider(request.user)
        provider = resolved_provider.instance
        participants = relationship_participants(
            request.user, list(plan.requirements.relationship_order),
        )
        system_prompt, user_prompt = build_judge_prompt(plan, participants, generated_text.strip())
        options = CompletionOptions(
            response_format='json',
            max_tokens=judge_max_tokens(len(judged)),
            reasoning_effort='low',
        )
        judge_id = uuid.uuid4()

        @log_llm_call(feature='consistency_check', sync=True)
        def _call_judge(user=None, generation_id=None):
            return provider.complete(system_prompt, user_prompt, options=options)

        try:
            completion = _call_judge(user=request.user, generation_id=judge_id)
        except ProviderError:
            raise
        except Exception as exc:
            logger.error('Judge LLM call failed type=%s', type(exc).__name__)
            return _error('generation_failed', '评估调用失败，请稍后重试', 500)

        result_text = completion.text
        finish_reason = (completion.finish_reason or '').lower()
        if finish_reason in _TRUNCATED_FINISH_REASONS:
            logger.warning(
                'Judge output truncated: code=evaluation_truncated items=%s max_tokens=%s '
                'response_chars=%s',
                len(judged), options.max_tokens, response_character_count(result_text),
            )
            return _error('evaluation_truncated', '评估结果被截断，请重试', 500)

        expected = {item.requirement.rid: item.requirement.dimension for item in judged}
        try:
            parsed = parse_judge_output(result_text, expected)
        except JudgeOutputInvalid as exc:
            logger.error(
                'Judge output invalid: code=evaluation_result_invalid '
                'error_type=%s response_chars=%s',
                type(exc).__name__, response_character_count(result_text),
            )
            return _error('evaluation_result_invalid', '评估结果格式异常，请重试', 500)

        scored = score_evaluation(plan, parsed, generated_text)
        if not new_client and scored['character_score'] is None:
            return _legacy_unavailable()
        reasoning = compose_reasoning(scored)
        references = _references(plan, participants, resolved_provider)

        judge_log = (
            LlmCallLog.objects.filter(generation_id=judge_id).order_by('-created_at').first()
        )
        if judge_log is None:
            logger.warning('judge_call_log not found for judge_id=%s', judge_id)

        score_obj = ConsistencyScore.objects.create(
            user=request.user,
            character=plan.character,
            au_mod=plan.au_mod,
            generation_log=generation_log,
            judge_call_log=judge_log,
            generated_text=generated_text,
            score=scored['character_score'],
            judge_reasoning=reasoning,
            judge_model=resolved_provider.definition.model,
            schema_version=SCHEMA_VERSION,
            legacy_path=plan.legacy_path,
            requirements=_planned_requirements(plan),
            judge_prompt_version=JUDGE_PROMPT_VERSION,
            item_results=scored['item_results'],
            dimensions=scored['dimensions'],
            red_lines=scored['red_lines'],
            length_check=scored['length_check'],
            uncertainties=scored['uncertainties'],
            total_score=scored['total_score'],
            basis=scored['basis'],
            reference_status={'warnings': plan.warnings, 'references': references},
            excluded_from_calibration=not plan.verified,
            judge_provider=getattr(resolved_provider, 'name', None),
            generation_provider=plan.generation_provider,
            generation_model=plan.generation_model,
            judge_raw_output=(result_text or '')[:JUDGE_RAW_OUTPUT_LIMIT],
        )

        return Response({
            'evaluation_id': str(score_obj.id),
            'schema_version': SCHEMA_VERSION,
            'verified': plan.verified,
            'legacy_path': plan.legacy_path,
            # 旧前端过渡期使用：score 为角色言行分项，reasoning 由服务端拼接
            'score': scored['character_score'],
            'reasoning': reasoning,
            'total_score': scored['total_score'],
            'dimensions': scored['dimensions'],
            'item_results': scored['item_results'],
            'red_lines': scored['red_lines'],
            'length_check': scored['length_check'],
            'uncertainties': scored['uncertainties'],
            'basis': scored['basis'],
            'references': references,
            'warnings': plan.warnings,
        })


class RateView(APIView):
    """
    PATCH /api/evaluation/score/<uuid:pk>/rate/

    用户提交人工评分。有用户评分时，最终分数 = 用户分 × 0.7 + LLM 分 × 0.3。
    这是个性化校准机制（evaluation.md §6）的数据入口，评分历史后续用于
    校准 judge 的评分标准。
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        raw = request.data.get('user_rating')
        if raw is None:
            return Response(
                {'code': 'missing_user_rating', 'detail': '缺少 user_rating 参数'},
                status=400,
            )

        try:
            user_rating = int(raw)
            if not 0 <= user_rating <= 10:
                raise ValueError
        except (ValueError, TypeError):
            return Response(
                {
                    'code': 'invalid_user_rating',
                    'detail': 'user_rating 必须为 0-10 整数',
                },
                status=400,
            )

        try:
            score_obj = ConsistencyScore.objects.get(id=pk, user=request.user)
        except ConsistencyScore.DoesNotExist:
            return Response(
                {'code': 'evaluation_not_found', 'detail': '评估记录不存在'},
                status=404,
            )

        score_obj.user_rating = user_rating
        score_obj.user_rated_at = timezone.now()
        score_obj.save(update_fields=['user_rating', 'user_rated_at'])

        return Response({
            'evaluation_id': str(score_obj.id),
            'user_rating': score_obj.user_rating,
            'llm_score': score_obj.score,
            'final_score': score_obj.final_score,
        })

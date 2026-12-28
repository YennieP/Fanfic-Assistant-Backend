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
from .models import ConsistencyScore, EvaluationFeedback
from .plan import (
    EvaluationRejected,
    build_legacy_plan,
    build_verified_plan,
    parse_generation_id,
    read_receipt,
    relationship_participants,
)
from .prompt import (
    JUDGE_PROMPT_VERSION,
    build_judge_prompt,
    judge_max_tokens,
    normalize_note_language,
)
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
        # 模型写的说明用评估当时的界面语言；旧前端不带这个字段时按中文（UX-012）
        note_language = normalize_note_language(data.get('note_language'))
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
        system_prompt, user_prompt = build_judge_prompt(
            plan, participants, generated_text.strip(), note_language,
        )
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
            reference_status={
                'warnings': plan.warnings,
                'references': references,
                'note_language': note_language,
            },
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
            'note_language': note_language,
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


def _parse_rating(raw) -> int | None:
    """0-10 的整数分；接受 JSON 整数、整数值的浮点数和纯数字字符串，其余返回 None。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        return None
    return value if 0 <= value <= 10 else None


def _own_evaluation(request, pk):
    """只取当前用户自己的评估；别人的评估与不存在一样返回 404，不泄露是否存在。"""
    return ConsistencyScore.objects.filter(id=pk, user=request.user).first()


class OverallRatingView(APIView):
    """
    PATCH /api/evaluation/score/<uuid:pk>/overall-rating/

    作者对整段的人工评分（EVAL-007 方案 §7.3），写入 overall_user_rating。
    只接受 EVAL-007 新记录：旧记录没有总分，整体分无从合成，继续用 rate 接口。
    作者评分不改写模型的分数与封顶；final_score 按 §7.2 第 1 个分支计算。
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        if 'overall_user_rating' not in request.data:
            return _error('missing_overall_user_rating', '缺少 overallUserRating 参数', 400)
        rating = _parse_rating(request.data.get('overall_user_rating'))
        if rating is None:
            return _error('invalid_overall_user_rating', 'overallUserRating 必须为 0-10 整数', 400)

        evaluation = _own_evaluation(request, pk)
        if evaluation is None:
            return _error('evaluation_not_found', '评估记录不存在', 404)
        if evaluation.schema_version is None:
            return _error(
                'legacy_evaluation_record',
                '这是旧版评估记录，没有总分，请用旧的评分接口',
                409,
            )

        evaluation.overall_user_rating = rating
        evaluation.overall_user_rated_at = timezone.now()
        evaluation.save(update_fields=['overall_user_rating', 'overall_user_rated_at'])
        return Response({
            'evaluation_id': str(evaluation.id),
            'overall_user_rating': evaluation.overall_user_rating,
            'overall_user_rated_at': evaluation.overall_user_rated_at,
            'total_score': evaluation.total_score,
            'final_score': evaluation.final_score,
        })


FEEDBACK_VERDICTS = ('correct', 'incorrect')
_FEEDBACK_REQ_MAX_LENGTH = EvaluationFeedback._meta.get_field('req').max_length


def _feedback_payload(evaluation) -> dict:
    return {
        'evaluation_id': str(evaluation.id),
        'feedback': [
            {
                'dimension': item.dimension,
                'req': item.req,
                'verdict': item.verdict,
                'updated_at': item.updated_at,
            }
            for item in evaluation.feedback.order_by('dimension', 'req')
        ],
    }


class FeedbackView(APIView):
    """
    GET /api/evaluation/score/<uuid:pk>/feedback/
    PUT /api/evaluation/score/<uuid:pk>/feedback/

    作者对那一次评分模型输出的“判对 / 判错”（EVAL-007 方案 §7.3）。
    - dimension 必须是这条评估里出现过的分项；req 为空字符串表示整个分项，
      否则必须是该分项下交给评分模型判定过的要求编号。
    - 同一 (evaluation, dimension, req) 只有一条，写入用数据库 upsert，连点或多标签页
      同时提交不会产生重复，后写入的判定生效。
    - 作者判定不改写模型分数与封顶；重新评估是另一条评估，旧反馈留在旧评估上。
    两个方法都返回这条评估当前的全部反馈。
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        evaluation = _own_evaluation(request, pk)
        if evaluation is None:
            return _error('evaluation_not_found', '评估记录不存在', 404)
        return Response(_feedback_payload(evaluation))

    def put(self, request, pk):
        dimension = request.data.get('dimension')
        req = request.data.get('req', '')
        verdict = request.data.get('verdict')
        if req is None:
            req = ''
        if not isinstance(dimension, str) or not dimension:
            return _error('invalid_feedback', 'dimension 必须是分项代码', 400)
        if not isinstance(req, str) or len(req) > _FEEDBACK_REQ_MAX_LENGTH:
            return _error('invalid_feedback', 'req 必须是要求编号或空字符串', 400)
        if verdict not in FEEDBACK_VERDICTS:
            return _error('invalid_feedback', 'verdict 必须是 correct 或 incorrect', 400)

        evaluation = _own_evaluation(request, pk)
        if evaluation is None:
            return _error('evaluation_not_found', '评估记录不存在', 404)
        if evaluation.schema_version is None:
            return _error('legacy_evaluation_record', '这是旧版评估记录，没有分项，不能标记判对或判错', 409)

        dimensions = {
            entry.get('dimension')
            for entry in evaluation.dimensions or []
            if isinstance(entry, dict)
        }
        if dimension not in dimensions:
            return _error('feedback_target_not_found', '这条评估里没有这个分项', 400)
        if req:
            judged = {
                entry.get('rid')
                for entry in evaluation.requirements or []
                if isinstance(entry, dict)
                and entry.get('dimension') == dimension
                and entry.get('judge')
            }
            if req not in judged:
                return _error('feedback_target_not_found', '这个分项里没有这条要求', 400)

        now = timezone.now()
        EvaluationFeedback.objects.bulk_create(
            [EvaluationFeedback(
                evaluation=evaluation, dimension=dimension, req=req, verdict=verdict,
                created_at=now, updated_at=now,
            )],
            update_conflicts=True,
            unique_fields=['evaluation', 'dimension', 'req'],
            update_fields=['verdict', 'updated_at'],
        )
        return Response(_feedback_payload(evaluation))

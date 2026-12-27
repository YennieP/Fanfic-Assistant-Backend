from django.contrib import admin
from django.db.models import Avg
from django.utils.timezone import now
from .models import ConsistencyScore


@admin.register(ConsistencyScore)
class ConsistencyScoreAdmin(admin.ModelAdmin):
    # schema_version 为空是 EVAL-007 之前的旧记录：score 是整体人设分；
    # 新记录的 score 是角色言行分项，整体看 total_score。
    list_display = [
        'character', 'schema_version', 'score', 'total_score', 'legacy_path',
        'judge_model', 'user', 'created_at',
    ]
    list_filter = ['schema_version', 'legacy_path', 'score', 'judge_model']
    readonly_fields = [
        'id', 'user', 'character', 'au_mod',
        'generation_log', 'judge_call_log',
        'score', 'judge_reasoning', 'judge_model', 'created_at',
        # EVAL-007 新增的模型输出列同样只读；作者评分列与 user_rating 一样不设只读。
        'schema_version', 'legacy_path', 'requirements', 'judge_prompt_version',
        'item_results', 'dimensions', 'red_lines', 'length_check', 'uncertainties',
        'total_score', 'basis', 'reference_status', 'excluded_from_calibration',
        'judge_provider', 'generation_provider', 'generation_model', 'judge_raw_output',
    ]
    search_fields = ['character__name', 'judge_reasoning']

    def changelist_view(self, request, extra_context=None):
        qs = self.model.objects.filter(created_at__date=now().date())
        count = qs.count()
        # 旧记录的 score 与新记录的总分口径不同，分开求平均
        legacy_avg = qs.filter(schema_version__isnull=True).aggregate(avg=Avg('score'))['avg']
        total_avg = qs.filter(schema_version__isnull=False).aggregate(avg=Avg('total_score'))['avg']
        extra_context = extra_context or {}
        extra_context['summary'] = {
            'today_count': count,
            'today_avg_score': round(legacy_avg, 1) if legacy_avg is not None else '—',
            'today_avg_total_score': round(total_avg, 1) if total_avg is not None else '—',
        }
        return super().changelist_view(request, extra_context)
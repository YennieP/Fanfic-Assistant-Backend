from fractions import Fraction

from django.db import models
from django.contrib.auth.models import User
import uuid

from characters.models import BaseCard, AUMod
from logs.models import LlmCallLog


class ConsistencyScore(models.Model):
    """
    LLM-as-judge 一致性评估结果。

    关联关系：
      generation_log  → 被评估的那次生成调用的 LlmCallLog
      judge_call_log  → 本次评估调用的 LlmCallLog（judge 自身）
      两者都通过 generation_id 关联，便于 admin 追溯完整链路。

    评分权重（evaluation.md §4）：
      只有 LLM 分时直接使用 LLM 分；
      同时有用户评分时：final = user_rating × 0.7 + score × 0.3
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    character = models.ForeignKey(
        BaseCard, null=True, on_delete=models.SET_NULL, related_name='consistency_scores'
    )
    au_mod = models.ForeignKey(
        AUMod, null=True, blank=True, on_delete=models.SET_NULL
    )
    generation_log = models.ForeignKey(
        LlmCallLog, null=True, on_delete=models.SET_NULL,
        related_name='consistency_scores',
        help_text='被评估的生成调用记录'
    )
    judge_call_log = models.ForeignKey(
        LlmCallLog, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='judge_scores',
        help_text='本次 judge 调用记录'
    )

    generated_text = models.TextField(help_text='被评估的生成文本')
    # EVAL-007 起新记录在此存“角色言行”分项分数；该分项未评估时为空（方案决定 D5）。
    score = models.IntegerField(
        null=True, blank=True,
        help_text='旧记录：LLM judge 整体人设分；EVAL-007 新记录：角色言行分项分数。0-10，未评估为空',
    )
    judge_reasoning = models.TextField(help_text='judge 的评分理由')
    judge_model = models.CharField(max_length=64, help_text='执行评估的模型名')

    # ── Scaffold: 用户人工评分（evaluation.md §4，个性化校准前置）────────
    # null 表示用户尚未人工评分
    user_rating = models.IntegerField(
        null=True, blank=True,
        help_text='用户人工评分，0-10；null 表示未评分'
    )
    user_rated_at = models.DateTimeField(
        null=True, blank=True,
        help_text='用户提交人工评分的时间'
    )

    # ── EVAL-007 逐条核对（方案 §7.1）──────────────────────────────
    # 全部可为空：迁移执行时仍在运行的旧代码插入新行不带这些列，不能因 NOT NULL 失败；
    # 旧记录这些列都为空，schema_version 为空即旧记录。
    LEGACY_PATH_CHOICES = [
        ('none', '已校验（有回执）'),
        ('no_receipt', '没有回执'),
        ('issue_failed', '回执签发失败'),
        ('unknown_version', '回执版本不认识'),
    ]
    schema_version = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text='评估记录格式版本；空为 EVAL-007 之前的旧记录'
    )
    legacy_path = models.CharField(
        max_length=16, null=True, blank=True, choices=LEGACY_PATH_CHOICES,
        help_text='none 为已校验；其余为未校验的原因'
    )
    requirements = models.JSONField(
        null=True, blank=True, help_text='评分时用的要求清单：编号、来源、文字、哈希、注入状态'
    )
    judge_prompt_version = models.CharField(max_length=32, null=True, blank=True)
    item_results = models.JSONField(null=True, blank=True, help_text='逐条结果')
    dimensions = models.JSONField(null=True, blank=True, help_text='各分项结果')
    red_lines = models.JSONField(null=True, blank=True, help_text='红线与禁止项逐条判定')
    length_check = models.JSONField(null=True, blank=True, help_text='篇幅程序计数结果')
    uncertainties = models.JSONField(null=True, blank=True, help_text='不确定项')
    total_score = models.FloatField(
        null=True, blank=True, help_text='总分（封顶后）；角色言行未评估时为空'
    )
    basis = models.JSONField(
        null=True, blank=True, help_text='总分由哪几项合成、各分项 k/n、封顶情况、未注入条目数'
    )
    reference_status = models.JSONField(
        null=True, blank=True, help_text='资料缺失、改动等警告，对象列表'
    )
    excluded_from_calibration = models.BooleanField(
        null=True, blank=True, help_text='为真时不进 EVAL-002 的权重校准'
    )
    judge_provider = models.CharField(max_length=32, null=True, blank=True)
    generation_provider = models.CharField(
        max_length=32, null=True, blank=True, help_text='取自回执'
    )
    generation_model = models.CharField(
        max_length=64, null=True, blank=True, help_text='取自回执'
    )
    overall_user_rating = models.IntegerField(
        null=True, blank=True, help_text='作者对整段的人工评分，0-10；空为未评分'
    )
    overall_user_rated_at = models.DateTimeField(null=True, blank=True)
    judge_raw_output = models.TextField(
        null=True, blank=True, help_text='评分模型原始输出，截断保存，供排查'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'character']),
            models.Index(fields=['created_at']),
            models.Index(fields=['score']),
        ]

    def __str__(self):
        char_name = self.character.name if self.character else '已删除角色'
        date = self.created_at.date() if self.created_at else '未保存'
        if self.schema_version is None:
            return f'{char_name} {self.score}/10 ({date})'
        total = '—' if self.total_score is None else self.total_score
        character = '—' if self.score is None else self.score
        return f'{char_name} 总分 {total} · 角色言行 {character} (v{self.schema_version}, {date})'

    @property
    def final_score(self) -> float | None:
        """加权最终分数，按 EVAL-007 方案 §7.2 的顺序取值；没有可用分数时为 None。

        1. 作者整体分与总分都有：整体分 × 0.7 + 总分 × 0.3；作者打了整体分但没有总分时为 None；
        2. 旧口径的作者评分与有效的角色分都有：user_rating × 0.7 + score × 0.3；
        3. 只有模型分：新记录取总分，旧记录取 score；
        4. 都没有：None。
        """
        if self.schema_version is not None and self.overall_user_rating is not None:
            if self.total_score is None:
                return None
            # 总分有一位小数，加权后可能落在百分位的 5 上；与总分一样按四舍五入，不用 round 的银行家舍入。
            composite = Fraction(7 * self.overall_user_rating, 10) + Fraction(3, 10) * Fraction(str(self.total_score))
            return float(Fraction(int(composite * 20 + 1) // 2, 10))
        if self.user_rating is not None and self.score is not None:
            return round(self.user_rating * 0.7 + self.score * 0.3, 1)
        if self.schema_version is not None:
            return self.total_score
        return float(self.score) if self.score is not None else None


class EvaluationFeedback(models.Model):
    """
    作者对某一次评分模型输出的“判对 / 判错”（EVAL-007 方案 §7.1、§7.3）。

    挂在那一次评估上；重新评估后旧反馈留在旧评估里。req 为空字符串表示针对整个分项。
    唯一约束保证同一目标只有一条，写入用 upsert。
    """
    evaluation = models.ForeignKey(
        ConsistencyScore, on_delete=models.CASCADE, related_name='feedback'
    )
    dimension = models.CharField(max_length=32, help_text='分项代码')
    req = models.CharField(
        max_length=64, blank=True, default='',
        help_text='要求编号；空字符串表示整个分项',
    )
    verdict = models.CharField(max_length=16, help_text='作者的判定')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['evaluation', 'dimension', 'req'],
                name='evaluation_feedback_unique_target',
            ),
        ]

    def __str__(self):
        target = self.req or '整项'
        return f'{self.evaluation_id} {self.dimension}/{target}: {self.verdict}'

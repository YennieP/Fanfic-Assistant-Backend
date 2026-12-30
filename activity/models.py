"""首页起居注用的活动记录（UX-007 H0a，只有表结构）。

每条记录对应用户自己做的一件事：入库、上传，新建、修订或删除角色卡与关系。
只存类型、对象 ID、当时的对象名、时间，入库另存段数；不存正文。
对象 ID 不设外键：对象删除后记录仍在，起居注照样写当时的名字。
删除账户时随用户一并删除。写入与读取接口在 H0b，本批不写任何记录。
"""
import uuid

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class ActivityRecord(models.Model):
    class Action(models.TextChoices):
        CREATE = 'create', '新建'
        UPDATE = 'update', '修订'
        DELETE = 'delete', '删除'
        UPLOAD = 'upload', '上传'
        INGEST = 'ingest', '入库'

    class ObjectType(models.TextChoices):
        CHARACTER = 'character', '角色卡'
        RELATIONSHIP = 'relationship', '关系'
        ARTICLE = 'article', '文章'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # 按用户取最近记录的组合索引以 user_id 开头，外键不再单独建索引。
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='activity_records',
        db_index=False,
    )
    action = models.CharField(max_length=16, choices=Action.choices)
    object_type = models.CharField(max_length=16, choices=ObjectType.choices)
    object_id = models.UUIDField(help_text='不设外键，对象删除后记录仍保留')
    object_name = models.CharField(
        max_length=255, help_text='记录时的对象名，之后改名或删除都不回写'
    )
    count = models.PositiveIntegerField(
        null=True, blank=True, help_text='入库的段数；其他类型为空'
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['user', '-created_at'], name='activity_user_recent_idx'
            ),
        ]

    def __str__(self):
        return f'{self.get_action_display()} {self.object_name} ({self.created_at:%Y-%m-%d})'

"""写活动记录（UX-007 H0b）。

在用户自己的写操作成功之后调用：入库、上传，新建、修订、删除角色卡与关系；
AU 设定的新建、修改、删除记为修订所属角色卡（产品所有者 2026-12-30 决定）。

记录只是首页起居注的素材，写入失败不能让用户的保存失败：记录在独立的
savepoint 里写，出错时回滚这一条、记日志，原操作照常返回。
数据库不检查动作与对象类型的取值，这里先校验。
"""
import logging

from django.db import transaction

from .models import ActivityRecord

logger = logging.getLogger(__name__)

NAME_MAX = ActivityRecord._meta.get_field('object_name').max_length
_ACTIONS = set(ActivityRecord.Action.values)
_OBJECT_TYPES = set(ActivityRecord.ObjectType.values)


def clip_name(name):
    """对象名超过列宽时截断，末尾加省略号。"""
    name = (name or '').strip()
    if len(name) <= NAME_MAX:
        return name
    return name[: NAME_MAX - 1] + '…'


def _participant_names(relationship):
    return list(
        relationship.memberships.order_by('created_at', 'id').values_list(
            'character__name', flat=True
        )
    )


def relationship_name(relationship):
    """关系没有名称字段（REL-006 未落地），按参与者加入顺序用“ × ”连接。

    读不出参与者时返回 None，record() 随之跳过这一条，不让已成功的保存变成 500。
    """
    try:
        with transaction.atomic():
            return ' × '.join(_participant_names(relationship))
    except Exception:
        logger.exception('activity relationship name failed')
        return None


def record(user, action, object_type, object_id, object_name, count=None):
    """写一条活动记录；返回记录，失败时返回 None。

    object_name 为 None 表示调用方没能取到名字，这一条跳过。
    """
    if action not in _ACTIONS:
        raise ValueError(f'unknown activity action: {action!r}')
    if object_type not in _OBJECT_TYPES:
        raise ValueError(f'unknown activity object type: {object_type!r}')
    if count is not None and (action != ActivityRecord.Action.INGEST or count < 0):
        raise ValueError('count is only for ingest and must not be negative')
    if object_name is None:
        logger.error(
            'activity record skipped without a name action=%s object_type=%s',
            action, object_type,
        )
        return None
    try:
        with transaction.atomic():
            return ActivityRecord.objects.create(
                user=user,
                action=action,
                object_type=object_type,
                object_id=object_id,
                object_name=clip_name(object_name),
                count=count,
            )
    except Exception:
        logger.exception(
            'activity record failed action=%s object_type=%s', action, object_type
        )
        return None

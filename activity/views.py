"""首页起居注的只读接口（UX-007 H0b）。

GET /api/activity/recent/?tz=<IANA 时区>&limit=<1-20>

- 只返回当前用户的记录。
- 时区由浏览器每次请求带上，按它分日；不读用户表，也不用服务器的 TIME_ZONE。
- 同一天、同一对象、同一动作合成一行：时间取最近一次，对象名取最近一次记下的名字，
  入库段数相加；表里的记录不删不改（产品所有者 2026-12-30 决定）。
- 按最近一次的时间倒序，最多 limit 行（默认 4）。
- objectExists 表示对象现在是否还在，前端据此决定这一行能不能跳转。
"""
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Max, Q, Sum
from django.db.models.functions import TruncDate
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from characters.models import BaseCard, Relationship
from examples.models import Article

from .models import ActivityRecord

DEFAULT_LIMIT = 4
MAX_LIMIT = 20

_EXISTING = {
    ActivityRecord.ObjectType.CHARACTER: BaseCard,
    ActivityRecord.ObjectType.RELATIONSHIP: Relationship,
    ActivityRecord.ObjectType.ARTICLE: Article,
}


def _parse_timezone(raw):
    raw = (raw or '').strip()
    if not raw or len(raw) > 64:
        return None
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # tzdata 的目录名（如 America）会抛 IsADirectoryError，同样按无法识别处理。
        return None


def _parse_limit(raw):
    if raw in (None, ''):
        return DEFAULT_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if 1 <= value <= MAX_LIMIT:
        return value
    return None


class RecentActivityView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        tz = _parse_timezone(request.query_params.get('tz'))
        if tz is None:
            return Response(
                {'code': 'invalid_timezone', 'detail': '缺少或无法识别时区（tz），应为 IANA 时区名，如 Asia/Shanghai'},
                status=400,
            )
        limit = _parse_limit(request.query_params.get('limit'))
        if limit is None:
            return Response(
                {'code': 'invalid_limit', 'detail': f'limit 应为 1–{MAX_LIMIT} 的整数'},
                status=400,
            )

        mine = ActivityRecord.objects.filter(user=request.user)
        groups = list(
            mine.annotate(day=TruncDate('created_at', tzinfo=tz))
            .values('day', 'action', 'object_type', 'object_id')
            .annotate(latest_at=Max('created_at'), total=Sum('count'))
            .order_by('-latest_at', 'action', 'object_type', 'object_id')[:limit]
        )

        # 每组取最近一次记下的名字（最多 MAX_LIMIT 组，一次查询）。
        names = {}
        if groups:
            match = Q()
            for group in groups:
                match |= Q(
                    action=group['action'],
                    object_type=group['object_type'],
                    object_id=group['object_id'],
                    created_at=group['latest_at'],
                )
            for row in mine.filter(match).values(
                'action', 'object_type', 'object_id', 'created_at', 'object_name'
            ):
                key = (row['action'], row['object_type'], row['object_id'], row['created_at'])
                names.setdefault(key, row['object_name'])

        existing = set()
        for object_type, model in _EXISTING.items():
            ids = [g['object_id'] for g in groups if g['object_type'] == object_type]
            if ids:
                existing.update(
                    (object_type, pk)
                    for pk in model.objects.filter(
                        owner=request.user, id__in=ids
                    ).values_list('id', flat=True)
                )

        items = [
            {
                'date': group['day'].isoformat(),
                'latest_at': group['latest_at'],
                'action': group['action'],
                'object_type': group['object_type'],
                'object_id': group['object_id'],
                'object_name': names.get((
                    group['action'], group['object_type'],
                    group['object_id'], group['latest_at'],
                ), ''),
                'count': (
                    group['total']
                    if group['action'] == ActivityRecord.Action.INGEST
                    else None
                ),
                'object_exists': (group['object_type'], group['object_id']) in existing,
            }
            for group in groups
        ]
        return Response({'timezone': tz.key, 'items': items})

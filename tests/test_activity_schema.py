"""UX-007 H0a 活动记录表（activity 0001）的表结构契约。

只验证表结构：字段与可空性、对象删除后记录保留、删除账户时一并删除、
段数不能为负、按用户取最近记录有索引，以及 migration 能正反向执行。
写入与读取接口在 H0b，不在本批。
"""
import uuid

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from activity.models import ActivityRecord
from characters.models import BaseCard

BEFORE = [('activity', None)]
AFTER = [('activity', '0001_initial')]
TABLE = 'activity_activityrecord'


def _user(name='author'):
    return User.objects.create_user(username=name, password='x')


def _record(user, **overrides):
    fields = {
        'user': user,
        'action': ActivityRecord.Action.CREATE,
        'object_type': ActivityRecord.ObjectType.CHARACTER,
        'object_id': uuid.uuid4(),
        'object_name': '沈知遥',
    }
    fields.update(overrides)
    return ActivityRecord.objects.create(**fields)


def test_only_count_is_optional():
    optional = {
        field.name
        for field in ActivityRecord._meta.concrete_fields
        if field.null
    }
    assert optional == {'count'}


def test_record_stores_no_body_text():
    # 只存类型、对象 ID、当时的对象名、时间与段数，不存正文。
    names = {field.name for field in ActivityRecord._meta.concrete_fields}
    assert names == {
        'id', 'user', 'action', 'object_type', 'object_id',
        'object_name', 'count', 'created_at',
    }


def test_object_id_is_not_a_foreign_key():
    field = ActivityRecord._meta.get_field('object_id')
    assert not field.is_relation


@pytest.mark.django_db
def test_created_at_defaults_to_now_and_count_to_empty():
    record = _record(_user())
    record.refresh_from_db()
    assert record.created_at is not None
    assert record.count is None


@pytest.mark.django_db
def test_ingest_keeps_fragment_count():
    record = _record(
        _user(),
        action=ActivityRecord.Action.INGEST,
        object_type=ActivityRecord.ObjectType.ARTICLE,
        object_name='旧书店的第一个冬天',
        count=6,
    )
    record.refresh_from_db()
    assert record.count == 6


@pytest.mark.django_db
def test_count_cannot_be_negative():
    user = _user()
    with pytest.raises(IntegrityError), transaction.atomic():
        _record(user, count=-1)


@pytest.mark.django_db
def test_record_outlives_the_deleted_object():
    user = _user()
    card = BaseCard.objects.create(owner=user, name='沈知遥')
    card_id = card.id
    _record(user, object_id=card_id, object_name=card.name)
    card.delete()
    assert not BaseCard.objects.filter(pk=card_id).exists()
    record = ActivityRecord.objects.get()
    assert record.object_id == card_id
    assert record.object_name == '沈知遥'


@pytest.mark.django_db
def test_records_are_deleted_with_the_account():
    author, other = _user('author'), _user('other')
    _record(author)
    _record(author, action=ActivityRecord.Action.DELETE)
    _record(other)
    author.delete()
    assert list(ActivityRecord.objects.values_list('user__username', flat=True)) == ['other']


@pytest.mark.django_db
def test_default_order_is_newest_first():
    user = _user()
    older = _record(user, object_name='旧')
    newer = _record(user, object_name='新')
    ActivityRecord.objects.filter(pk=older.pk).update(
        created_at=newer.created_at.replace(year=newer.created_at.year - 1)
    )
    assert [r.object_name for r in ActivityRecord.objects.filter(user=user)] == ['新', '旧']


@pytest.mark.django_db
def test_recent_records_by_user_have_an_index():
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, TABLE)
    details = constraints['activity_user_recent_idx']
    assert details['index'] is True
    assert details['columns'] == ['user_id', 'created_at']
    # 组合索引已覆盖按用户查找，不再另有只含 user_id 的索引。
    user_only = [
        name for name, info in constraints.items()
        if info['index'] and info['columns'] == ['user_id']
    ]
    assert user_only == []


@pytest.mark.django_db(transaction=True)
def test_migration_creates_and_drops_only_its_table():
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    assert TABLE not in connection.introspection.table_names()
    tables_without = set(connection.introspection.table_names())

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)
    tables_with = set(connection.introspection.table_names())
    assert tables_with - tables_without == {TABLE}

    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    assert set(connection.introspection.table_names()) == tables_without

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())

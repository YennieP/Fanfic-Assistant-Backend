"""EVAL-007 第 2 步 migration（evaluation 0003）的表结构契约。

只验证表结构：新列全部可为空、旧记录与旧写法不受影响、score 允许为空、
评估反馈表的唯一约束与级联删除，以及 migration 能正反向执行。业务逻辑不在本批。
"""
import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from evaluation.models import ConsistencyScore, EvaluationFeedback

EVAL007_NULLABLE_FIELDS = [
    'schema_version', 'legacy_path', 'requirements', 'judge_prompt_version',
    'item_results', 'dimensions', 'red_lines', 'length_check', 'uncertainties',
    'total_score', 'basis', 'reference_status', 'excluded_from_calibration',
    'judge_provider', 'generation_provider', 'generation_model',
    'overall_user_rating', 'overall_user_rated_at', 'judge_raw_output',
]

BEFORE = [('evaluation', '0002_consistencyscore_user_rated_at_and_more')]
AFTER = [('evaluation', '0003_eval007_item_check_fields')]


def _score(**overrides):
    fields = {
        'generated_text': '正文',
        'score': 7,
        'judge_reasoning': '理由',
        'judge_model': 'fake',
    }
    fields.update(overrides)
    return ConsistencyScore.objects.create(**fields)


@pytest.mark.parametrize('name', EVAL007_NULLABLE_FIELDS)
def test_new_columns_are_nullable(name):
    field = ConsistencyScore._meta.get_field(name)
    assert field.null is True


def test_score_column_is_nullable():
    assert ConsistencyScore._meta.get_field('score').null is True


@pytest.mark.django_db
def test_old_style_record_leaves_new_columns_empty():
    # 旧代码只写旧列；新列必须保持为空，不能因 NOT NULL 失败。
    row = _score()
    row.refresh_from_db()
    for name in EVAL007_NULLABLE_FIELDS:
        assert getattr(row, name) is None, name


@pytest.mark.django_db
def test_score_may_be_null():
    row = _score(score=None)
    row.refresh_from_db()
    assert row.score is None


@pytest.mark.django_db
def test_feedback_target_is_unique_and_req_defaults_to_whole_dimension():
    evaluation = _score()
    first = EvaluationFeedback.objects.create(
        evaluation=evaluation, dimension='character', verdict='wrong'
    )
    assert first.req == ''
    EvaluationFeedback.objects.create(
        evaluation=evaluation, dimension='character', req='P1', verdict='right'
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        EvaluationFeedback.objects.create(
            evaluation=evaluation, dimension='character', verdict='right'
        )


@pytest.mark.django_db
def test_feedback_upsert_updates_existing_target():
    evaluation = _score()
    EvaluationFeedback.objects.create(
        evaluation=evaluation, dimension='scene', verdict='wrong'
    )
    EvaluationFeedback.objects.update_or_create(
        evaluation=evaluation, dimension='scene', req='',
        defaults={'verdict': 'right'},
    )
    assert list(EvaluationFeedback.objects.values_list('verdict', flat=True)) == ['right']


@pytest.mark.django_db
def test_feedback_is_deleted_with_its_evaluation():
    evaluation = _score()
    EvaluationFeedback.objects.create(
        evaluation=evaluation, dimension='plot', verdict='wrong'
    )
    evaluation.delete()
    assert EvaluationFeedback.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_migration_keeps_existing_rows_and_reverses_cleanly():
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    old_apps = executor.loader.project_state(BEFORE).apps
    OldScore = old_apps.get_model('evaluation', 'ConsistencyScore')
    old = OldScore.objects.create(
        generated_text='旧记录', score=6, judge_reasoning='r', judge_model='m'
    )

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)
    new_apps = executor.loader.project_state(AFTER).apps
    NewScore = new_apps.get_model('evaluation', 'ConsistencyScore')
    migrated = NewScore.objects.get(pk=old.pk)
    assert migrated.score == 6
    assert migrated.schema_version is None
    assert migrated.total_score is None
    assert 'evaluation_evaluationfeedback' in connection.introspection.table_names()

    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    assert 'evaluation_evaluationfeedback' not in connection.introspection.table_names()
    assert OldScore.objects.get(pk=old.pk).score == 6

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())

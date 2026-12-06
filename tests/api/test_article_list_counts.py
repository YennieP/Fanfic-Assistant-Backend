import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from examples.models import Article, Fragment
from examples.serializers import ArticleListSerializer
from tests.factories import BaseCardFactory


ARTICLES_URL = '/api/examples/articles/'


def _article(user, title='文章'):
    character = BaseCardFactory(owner=user)
    return Article.objects.create(owner=user, character=character, title=title, content='正文')


def _fragment(article, order, fragment_type='story', is_confirmed=False):
    return Fragment.objects.create(
        owner=article.owner,
        article=article,
        character=article.character,
        text=f'片段 {order}',
        tags={'scene_type': '日常'},
        is_confirmed=is_confirmed,
        order=order,
        fragment_type=fragment_type,
        start_line=order,
        end_line=order,
    )


def _mixed_article(user):
    # 3 段正文已入库、2 段正文待入库、2 段跳过；另有一段已入库后被改成跳过
    article = _article(user)
    order = 0
    for confirmed in (True, True, True, False, False):
        order += 1
        _fragment(article, order, 'story', confirmed)
    for _ in range(2):
        order += 1
        _fragment(article, order, 'skip', False)
    order += 1
    _fragment(article, order, 'skip', True)
    return article


@pytest.mark.django_db
def test_article_list_counts_story_and_pending_fragments_separately_from_skips(
    api_client, user_factory,
):
    user = user_factory()
    _mixed_article(user)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    item = response.data[0]
    assert item['fragment_count'] == 8
    assert item['confirmed_count'] == 4
    assert item['story_count'] == 5
    assert item['pending_count'] == 2


@pytest.mark.django_db
def test_article_list_pending_count_is_zero_when_every_story_fragment_is_indexed(
    api_client, user_factory,
):
    user = user_factory()
    article = _article(user)
    _fragment(article, 1, 'story', True)
    _fragment(article, 2, 'skip', False)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    item = response.data[0]
    assert item['story_count'] == 1
    assert item['pending_count'] == 0
    # 旧口径包含跳过的段，所以仍然不相等
    assert item['confirmed_count'] < item['fragment_count']


@pytest.mark.django_db
def test_article_list_counts_are_zero_without_fragments(api_client, user_factory):
    user = user_factory()
    _article(user)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    item = response.data[0]
    assert (item['fragment_count'], item['confirmed_count'], item['story_count'], item['pending_count']) == (0, 0, 0, 0)


@pytest.mark.django_db
def test_article_list_counts_only_fragments_of_each_article(api_client, user_factory):
    user = user_factory()
    first = _mixed_article(user)
    second = _article(user, title='第二篇')
    _fragment(second, 1, 'story', False)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    by_id = {str(item['id']): item for item in response.data}
    assert by_id[str(first.id)]['story_count'] == 5
    assert by_id[str(second.id)]['story_count'] == 1
    assert by_id[str(second.id)]['pending_count'] == 1
    assert by_id[str(second.id)]['fragment_count'] == 1


@pytest.mark.django_db
def test_article_list_query_count_does_not_grow_with_articles(api_client, user_factory):
    user = user_factory()
    api_client.force_authenticate(user=user)
    _mixed_article(user)
    with CaptureQueriesContext(connection) as one:
        api_client.get(ARTICLES_URL)

    for _ in range(4):
        _mixed_article(user)
    with CaptureQueriesContext(connection) as five:
        response = api_client.get(ARTICLES_URL)

    assert len(response.data) == 5
    assert len(five.captured_queries) == len(one.captured_queries)


@pytest.mark.django_db
def test_article_list_serializer_counts_without_annotations(user_factory):
    user = user_factory()
    article = _mixed_article(user)

    data = ArticleListSerializer(article).data

    assert (data['fragment_count'], data['confirmed_count'], data['story_count'], data['pending_count']) == (8, 4, 5, 2)


@pytest.mark.django_db
def test_article_list_counts_without_grouping_the_article_query(api_client, user_factory):
    # 计数放进子查询：文章查询本身不分组，正文开头的切片不会按片段数重复计算
    user = user_factory()
    _mixed_article(user)
    api_client.force_authenticate(user=user)

    with CaptureQueriesContext(connection) as queries:
        response = api_client.get(ARTICLES_URL)

    item = response.data[0]
    assert (item['fragment_count'], item['confirmed_count'], item['story_count'], item['pending_count']) == (8, 4, 5, 2)
    selects = [
        q['sql'] for q in queries.captured_queries
        if 'FROM "examples_article"' in q['sql'] and q['sql'].lstrip().upper().startswith('SELECT')
    ]
    assert selects
    for sql in selects:
        assert 'GROUP BY' not in sql.upper(), sql

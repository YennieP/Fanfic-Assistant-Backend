import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from examples.models import Article
from examples.serializers import ARTICLE_EXCERPT_LENGTH, ArticleListSerializer
from tests.factories import BaseCardFactory


ARTICLES_URL = '/api/examples/articles/'


def _create(user, content, title='文章'):
    return Article.objects.create(
        owner=user,
        character=BaseCardFactory(owner=user),
        title=title,
        content=content,
    )


@pytest.mark.django_db
def test_article_list_returns_short_content_as_excerpt_with_whitespace_collapsed(
    api_client, user_factory,
):
    user = user_factory()
    _create(user, '  雨夜。\n\n他推开门，\t灯还亮着。  ')
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    assert response.status_code == 200
    assert response.data[0]['excerpt'] == '雨夜。 他推开门， 灯还亮着。'


@pytest.mark.django_db
def test_article_list_truncates_long_content_with_ellipsis(api_client, user_factory):
    user = user_factory()
    body = ''.join(chr(0x4E00 + i) for i in range(ARTICLE_EXCERPT_LENGTH + 50))
    _create(user, body)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    excerpt = response.data[0]['excerpt']
    assert excerpt == body[:ARTICLE_EXCERPT_LENGTH] + '…'


@pytest.mark.django_db
def test_article_list_keeps_exact_length_content_without_ellipsis(api_client, user_factory):
    user = user_factory()
    body = '字' * ARTICLE_EXCERPT_LENGTH
    _create(user, body)
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    assert response.data[0]['excerpt'] == body


@pytest.mark.django_db
def test_article_list_reads_full_content_when_leading_whitespace_fills_the_window(
    api_client, user_factory,
):
    # 正文开头的空白比列表查询读取的部分还长：补读全文，不能把后面的正文当作不存在
    user = user_factory()
    _create(user, ' ' * 3000 + '开头' + '\n' * 3000 + '后文')
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    assert response.data[0]['excerpt'] == '开头 后文'


@pytest.mark.django_db
def test_article_list_excerpt_is_empty_for_blank_content(api_client, user_factory):
    user = user_factory()
    _create(user, '   \n  ')
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    assert response.data[0]['excerpt'] == ''


@pytest.mark.django_db
def test_article_list_does_not_read_full_content_column(api_client, user_factory):
    user = user_factory()
    _create(user, '正文' * 5000)
    api_client.force_authenticate(user=user)

    with CaptureQueriesContext(connection) as queries:
        response = api_client.get(ARTICLES_URL)

    assert response.status_code == 200
    article_selects = [
        q['sql'] for q in queries.captured_queries
        if 'FROM "examples_article"' in q['sql'] and q['sql'].lstrip().upper().startswith('SELECT')
    ]
    assert article_selects
    bare_content = re.compile(r'(?:SELECT |, )"examples_article"\."content"(?:, | FROM )')
    for sql in article_selects:
        assert not bare_content.search(sql), sql


@pytest.mark.django_db
def test_article_list_serializer_falls_back_to_content_without_annotation(user_factory):
    user = user_factory()
    article = _create(user, '直接序列化\n的文章')

    assert ArticleListSerializer(article).data['excerpt'] == '直接序列化 的文章'


@pytest.mark.django_db
def test_article_list_response_keeps_existing_fields(api_client, user_factory):
    user = user_factory()
    article = _create(user, '正文', title='旧书店')
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    item = response.data[0]
    assert str(item['id']) == str(article.id)
    assert item['title'] == '旧书店'
    assert item['fragment_count'] == 0
    assert item['confirmed_count'] == 0
    assert 'content' not in item

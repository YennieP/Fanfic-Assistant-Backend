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


def _article_selects(queries):
    return [
        q['sql'] for q in queries.captured_queries
        if 'FROM "examples_article"' in q['sql'] and q['sql'].lstrip().upper().startswith('SELECT')
    ]


@pytest.mark.django_db
def test_article_list_does_not_measure_full_content_length(api_client, user_factory):
    # 取正文长度要把整篇正文读出来扫一遍；判断后面还有没有内容改用多读一个字的窗口
    user = user_factory()
    _create(user, '正文' * 5000)
    api_client.force_authenticate(user=user)

    with CaptureQueriesContext(connection) as queries:
        response = api_client.get(ARTICLES_URL)

    assert response.status_code == 200
    selects = _article_selects(queries)
    assert selects
    for sql in selects:
        assert 'LENGTH(' not in sql.upper(), sql


@pytest.mark.django_db
def test_article_list_does_not_reread_content_when_the_window_covers_it(api_client, user_factory):
    # 开头空白不少，但整篇都在读到的窗口里：不需要补读全文
    user = user_factory()
    _create(user, ' ' * 400 + '开头')
    api_client.force_authenticate(user=user)

    with CaptureQueriesContext(connection) as queries:
        response = api_client.get(ARTICLES_URL)

    assert response.data[0]['excerpt'] == '开头'
    assert len(_article_selects(queries)) == 1


@pytest.mark.django_db
def test_article_list_rereads_content_just_past_the_window(api_client, user_factory):
    # 正文刚好比窗口多出一点：后面的字也要算进摘要
    user = user_factory()
    _create(user, ' ' * 512 + '后文')
    api_client.force_authenticate(user=user)

    response = api_client.get(ARTICLES_URL)

    assert response.data[0]['excerpt'] == '后文'


@pytest.mark.django_db
def test_article_list_excerpt_is_empty_when_article_is_deleted_before_reread(user_factory):
    # 列表查询之后、补读全文之前文章被删：这一篇给空摘要，整页不报错
    from examples.serializers import with_article_list_annotations

    user = user_factory()
    article = _create(user, ' ' * 3000 + '开头')
    articles = list(with_article_list_annotations(Article.objects.filter(owner=user)))
    Article.objects.filter(pk=article.pk).delete()

    data = ArticleListSerializer(articles, many=True).data

    assert data[0]['excerpt'] == ''

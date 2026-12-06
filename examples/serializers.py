from django.db.models import Func, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Substr
from rest_framework import serializers
from .models import Article, Fragment

# 文章列表卡片上的摘要：正文压缩空白后的前若干字，超出时以省略号结尾
ARTICLE_EXCERPT_LENGTH = 120
# 列表查询只读正文开头这么多字，不把整篇正文读出来
ARTICLE_EXCERPT_SOURCE_LENGTH = 512


def _fragment_count(condition=None):
    """
    某篇文章的片段数，作为文章查询里的关联子查询。
    子查询没有 GROUP BY，总是返回一行（没有片段时是 0），
    文章查询本身也就不需要分组。
    """
    fragments = Fragment.objects.filter(article=OuterRef('pk'))
    if condition is not None:
        fragments = fragments.filter(condition)
    return Subquery(
        fragments.order_by().annotate(
            total=Func('pk', function='COUNT', output_field=IntegerField()),
        ).values('total'),
        output_field=IntegerField(),
    )


def with_article_list_annotations(queryset):
    """
    给文章列表查询加上摘要所需的正文开头（多读一个字，用来判断后面还有没有内容；
    不读整篇正文，也不取正文长度），以及各项片段计数（同一次查询里用子查询算出，
    不再每篇文章单独计数）。
    """
    return queryset.annotate(
        excerpt_source=Substr('content', 1, ARTICLE_EXCERPT_SOURCE_LENGTH + 1),
        fragment_total=_fragment_count(),
        confirmed_total=_fragment_count(Q(is_confirmed=True)),
        story_total=_fragment_count(Q(fragment_type='story')),
        pending_total=_fragment_count(Q(fragment_type='story', is_confirmed=False)),
    ).defer('content')


def _collapse_whitespace(text):
    return ' '.join(text.split())


def _full_content(obj):
    try:
        return obj.content or ''
    except Article.DoesNotExist:
        # 列表查询之后、补读全文之前文章已被删除：这一篇给空摘要，整页照常返回
        return ''


def build_article_excerpt(obj):
    source = getattr(obj, 'excerpt_source', None)
    if source is None:
        text = _collapse_whitespace(_full_content(obj))
    else:
        text = _collapse_whitespace(source)
        if len(text) <= ARTICLE_EXCERPT_LENGTH and len(source) > ARTICLE_EXCERPT_SOURCE_LENGTH:
            # 开头有大段空白，读到的部分不够判断：只为这一篇补读全文
            text = _collapse_whitespace(_full_content(obj))
    if len(text) <= ARTICLE_EXCERPT_LENGTH:
        return text
    return text[:ARTICLE_EXCERPT_LENGTH] + '…'


class FragmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Fragment
        fields = [
            'id', 'article', 'character', 'text', 'tags',
            'is_confirmed', 'order',
            # Scaffold: 连贯情绪弧 + 多角色标注预留字段
            'sequence_group', 'sequence_order', 'parent_fragment',
            'created_at', 'updated_at',
            'fragment_type', 'start_line', 'end_line',
        ]
        read_only_fields = [
            'id', 'article', 'parent_fragment', 'is_confirmed', 'order',
            'created_at', 'updated_at',
        ]


class FragmentPatchVersionSerializer(serializers.Serializer):
    updated_at = serializers.DateTimeField()

    def validate(self, attrs):
        if not any(field in self.initial_data for field in ('text', 'tags')):
            raise serializers.ValidationError(
                '至少需要提供 text 或 tags',
            )
        return attrs


class FragmentDeleteVersionSerializer(serializers.Serializer):
    updated_at = serializers.DateTimeField()


class ResolveConflictSerializer(serializers.Serializer):
    old_fragment_id = serializers.UUIDField()
    new_fragment_id = serializers.UUIDField()
    old_updated_at = serializers.DateTimeField()
    new_updated_at = serializers.DateTimeField()
    action = serializers.ChoiceField(choices=['keepOld', 'keepNew'])
    edited_new_text = serializers.CharField(allow_blank=True, trim_whitespace=False)

    def validate(self, attrs):
        if attrs['old_fragment_id'] == attrs['new_fragment_id']:
            raise serializers.ValidationError('新旧片段不能是同一个片段')
        return attrs


class ConfirmSelectedSerializer(serializers.Serializer):
    fragment_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
    )

    def validate_fragment_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('片段 ID 不能重复')
        return value


class ConflictPairSerializer(serializers.Serializer):
    old_fragment_id = serializers.UUIDField()
    new_fragment_id = serializers.UUIDField()
    old_updated_at = serializers.DateTimeField()
    new_updated_at = serializers.DateTimeField()

    def validate(self, attrs):
        if attrs['old_fragment_id'] == attrs['new_fragment_id']:
            raise serializers.ValidationError('新旧片段不能是同一个片段')
        return attrs


class ResolveConflictsSerializer(serializers.Serializer):
    conflicts = ConflictPairSerializer(many=True, allow_empty=False)

    def validate_conflicts(self, value):
        fragment_ids = [
            fragment_id
            for pair in value
            for fragment_id in (pair['old_fragment_id'], pair['new_fragment_id'])
        ]
        if len(fragment_ids) != len(set(fragment_ids)):
            raise serializers.ValidationError('同一片段不能出现在多个冲突对中')
        return value


class MergeFragmentsSerializer(serializers.Serializer):
    keep_fragment_id = serializers.UUIDField()
    delete_fragment_id = serializers.UUIDField()
    keep_updated_at = serializers.DateTimeField()
    delete_updated_at = serializers.DateTimeField()
    merged_text = serializers.CharField(allow_blank=False, trim_whitespace=False)

    def validate(self, attrs):
        if attrs['keep_fragment_id'] == attrs['delete_fragment_id']:
            raise serializers.ValidationError('待合并片段不能是同一个片段')
        if not attrs['merged_text'].strip():
            raise serializers.ValidationError({'merged_text': '合并后的内容不能为空'})
        return attrs


class ArticleListSerializer(serializers.ModelSerializer):
    character_name = serializers.CharField(source='character.name', read_only=True)
    fragment_count = serializers.SerializerMethodField()
    confirmed_count = serializers.SerializerMethodField()
    # 只算正文片段（跳过的段不入库）。没有未解决的冲突时，与文章页“待入库”的口径一致；
    # 重新切割后冲突还没解决时，未入库的冲突新版算作待入库，新旧两版都计入正文片段数，
    # 而文章页会把冲突新版单独标出、不算待入库（冲突配对是前端按文字重合度判断的）。
    story_count = serializers.SerializerMethodField()
    pending_count = serializers.SerializerMethodField()
    excerpt = serializers.SerializerMethodField()

    class Meta:
        model = Article
        fields = [
            'id', 'character', 'character_name', 'title', 'excerpt',
            'fragment_count', 'confirmed_count', 'story_count', 'pending_count',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    @staticmethod
    def _annotated(obj, name, fallback):
        value = getattr(obj, name, None)
        return fallback() if value is None else value

    def get_fragment_count(self, obj):
        return self._annotated(obj, 'fragment_total', lambda: obj.fragments.count())

    def get_confirmed_count(self, obj):
        return self._annotated(obj, 'confirmed_total', lambda: obj.fragments.filter(is_confirmed=True).count())

    def get_story_count(self, obj):
        return self._annotated(obj, 'story_total', lambda: obj.fragments.filter(fragment_type='story').count())

    def get_pending_count(self, obj):
        return self._annotated(
            obj, 'pending_total',
            lambda: obj.fragments.filter(fragment_type='story', is_confirmed=False).count(),
        )

    def get_excerpt(self, obj):
        return build_article_excerpt(obj)


class ArticleSerializer(serializers.ModelSerializer):
    character_name = serializers.CharField(source='character.name', read_only=True)
    fragments = FragmentSerializer(many=True, read_only=True)
    fragment_count = serializers.SerializerMethodField()
    confirmed_count = serializers.SerializerMethodField()

    class Meta:
        model = Article
        fields = [
            'id', 'character', 'character_name', 'title', 'content',
            'fragment_count', 'confirmed_count', 'fragments',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_fragment_count(self, obj):
        return obj.fragments.count()

    def get_confirmed_count(self, obj):
        return obj.fragments.filter(is_confirmed=True).count()

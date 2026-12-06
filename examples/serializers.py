from django.db.models.functions import Length, Substr
from rest_framework import serializers
from .models import Article, Fragment

# 文章列表卡片上的摘要：正文压缩空白后的前若干字，超出时以省略号结尾
ARTICLE_EXCERPT_LENGTH = 120
# 列表查询只读正文开头这么多字，不把整篇正文读出来
ARTICLE_EXCERPT_SOURCE_LENGTH = 512


def with_article_excerpt_source(queryset):
    """给文章查询加上摘要所需的正文开头和正文长度，并且不读整篇正文。"""
    return queryset.annotate(
        excerpt_source=Substr('content', 1, ARTICLE_EXCERPT_SOURCE_LENGTH),
        content_length=Length('content'),
    ).defer('content')


def _collapse_whitespace(text):
    return ' '.join(text.split())


def build_article_excerpt(obj):
    source = getattr(obj, 'excerpt_source', None)
    length = getattr(obj, 'content_length', None)
    if source is None or length is None:
        text = _collapse_whitespace(obj.content or '')
    else:
        text = _collapse_whitespace(source)
        if len(text) <= ARTICLE_EXCERPT_LENGTH and length > len(source):
            # 开头有大段空白，读到的部分不够判断：只为这一篇补读全文
            text = _collapse_whitespace(obj.content or '')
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
    excerpt = serializers.SerializerMethodField()

    class Meta:
        model = Article
        fields = [
            'id', 'character', 'character_name', 'title', 'excerpt',
            'fragment_count', 'confirmed_count', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_fragment_count(self, obj):
        return obj.fragments.count()

    def get_confirmed_count(self, obj):
        return obj.fragments.filter(is_confirmed=True).count()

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

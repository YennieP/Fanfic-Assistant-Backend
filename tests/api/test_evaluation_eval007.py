"""EVAL-007 第 3c 步：评估接口的新路径（回执）、旧路径、回退表、错误码、落库与限流。

先走真实生成接口拿到 done 事件里的回执，再调用评估接口；两边都用 FakeProvider，不调用模型。
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.core import signing
from django.urls import reverse

from characters.models import AUMod, BaseCard, Relationship, RelationshipMembership
from core.rate_limit import is_rate_limited
from evaluation.models import ConsistencyScore
from generation.providers.base import CompleteResult
from generation.receipts import RECEIPT_SALT, load_receipt
from logs.models import LlmCallLog
from tests.api.test_evaluation import judge_json
from tests.api.test_generate_stream import _parse_sse
from tests.factories import BaseCardFactory
from tests.fakes import FakeProvider

TEXT = '陈默把档案递给林宇，说：“我不会走。”'
SCENE = {'location': '档案室', 'intent': '交换线索', 'desiredLength': 'short'}


class JudgeProvider(FakeProvider):
    def __init__(self, text='{}', finish_reason=None):
        super().__init__(complete_text=text)
        self.finish_reason = finish_reason

    def complete(self, system_prompt, user_prompt, *, options):
        result = super().complete(system_prompt, user_prompt, options=options)
        return CompleteResult(
            text=result.text, model='fake-judge', prompt_tokens=10, completion_tokens=5,
            finish_reason=self.finish_reason,
        )


def _use_judge(monkeypatch, provider):
    monkeypatch.setattr(
        'evaluation.views.resolve_active_provider',
        lambda _user: SimpleNamespace(
            name='groq', instance=provider, definition=SimpleNamespace(model='judge-model'),
        ),
    )
    return provider


def _generate(api_client, monkeypatch, character, *, au=None, relationships=(), scene=SCENE, language='zh'):
    monkeypatch.setattr(
        'generation.views.resolve_active_provider',
        lambda _user: SimpleNamespace(name='gemini', instance=FakeProvider(chunks=[TEXT])),
    )
    payload = {
        'characterId': str(character.id),
        'sceneInput': scene,
        'outputLanguage': language,
        'activeRelationshipIds': [str(rel.id) for rel in relationships],
    }
    if au is not None:
        payload['auModId'] = str(au.id)
    events = _parse_sse(api_client.post(reverse('generate-stream'), data=payload, format='json'))
    done = events[-1]
    assert done['type'] == 'done' and done['receipt']
    return done


def _evaluate(api_client, done=None, *, receipt=..., text=TEXT, contract=True, **legacy):
    data = {'generatedText': text, **legacy}
    if done is not None:
        data['generationId'] = done['generationId']
        data['receipt'] = done['receipt'] if receipt is ... else receipt
    elif receipt is not ...:
        data['receipt'] = receipt
    if contract:
        data['clientContract'] = 1
    return api_client.post('/api/evaluation/score/', data=data, format='json')


@pytest.fixture
def author(make_user_with_key, api_client):
    user = make_user_with_key(provider='gemini')
    api_client.force_authenticate(user=user)
    character = BaseCardFactory(
        owner=user, name='陈默',
        quick_labels=[{'id': 'q-calm', 'content': '冷静'}, {'id': 'q-soft', 'content': '心软'}],
        forbidden_behaviors=[{'id': 'fb-1', 'content': '迁怒无辜'}],
    )
    partner = BaseCardFactory(owner=user, name='林宇')
    return SimpleNamespace(user=user, character=character, partner=partner)


def _rids(response, **match):
    entries = response.data['item_results'] + response.data['red_lines']
    return [
        e['rid'] for e in entries
        if all(e.get(key) == value for key, value in match.items())
    ]


def _dimension(response, name):
    return next(d for d in response.data['dimensions'] if d['dimension'] == name)


@pytest.mark.django_db
def test_verified_evaluation_reads_everything_from_the_receipt(api_client, monkeypatch, author):
    au = AUMod.objects.create(
        character=author.character, au_name='调查员 AU', role_title='调查员',
        quick_labels=[{'id': 'au-alert', 'content': '警觉'}],
        inherit_exclude={'quick_labels': ['q-soft']},
    )
    relationship = Relationship.objects.create(owner=author.user, overall_tone='互相信任')
    RelationshipMembership.objects.create(
        relationship=relationship, character=author.character,
        nicknames_for_others=[{'calls': '林宇', 'as': ['阿宇']}],
    )
    RelationshipMembership.objects.create(relationship=relationship, character=author.partner)
    done = _generate(api_client, monkeypatch, author.character, au=au, relationships=[relationship])

    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(
        ('P1', 'met'), ('P2', 'met'), ('P3', 'deviated', ['我不会走'], '身份没体现'),
        ('R1', 'met'), ('R2', 'missing', ['陈默把档案递给林宇'], '没叫阿宇'),
        ('S1', 'met'), ('G1', 'met'), ('F1', 'not_violated'), ('Y1', 'met'), ('Y2', 'met'),
        ('X9', 'met'),
        uncertainties=[('R2', '称呼不确定')],
    )))
    # 请求里的旧字段一律忽略：传别的角色也不影响
    response = _evaluate(api_client, done, characterId=str(author.partner.id))

    assert response.status_code == 200, response.data
    data = response.data
    assert (data['verified'], data['legacy_path'], data['schema_version']) == (True, 'none', 1)
    prompt = judge.complete_calls[0].user_prompt
    assert 'P2 性格标签：警觉' in prompt and '心软' not in prompt
    assert 'R2 （关系 1）称呼 林宇 为：阿宇' in prompt
    assert '关系 1 的参与者：陈默、林宇' in prompt
    assert '篇幅' not in prompt
    assert TEXT in prompt and '<<<待评文本开始>>>' in prompt
    assert judge.complete_calls[0].options.max_tokens == 1600

    assert _dimension(response, 'character') | {'counts': None} == {
        'dimension': 'character', 'k': 3, 'n': 3, 'counts': None, 'score': 7, 'status': 'scored',
    }
    assert _dimension(response, 'relationship')['score'] == 5
    assert data['score'] == 7
    # 7 × 0.5 + (5 + 10 + 10) / 3 × 0.5 = 7.6667 → 7.7
    assert data['total_score'] == 7.7
    assert data['length_check']['status'] == 'evaluated'
    assert data['basis']['unknown_ids'] == 1
    assert data['uncertainties'] == [{'rid': 'R2', 'kind': 'model', 'note': '称呼不确定'}]
    assert data['references']['au'] == {'id': str(au.id), 'name': '调查员 AU'}
    assert data['references']['generation'] == {'provider': 'gemini', 'model': load_receipt(done['receipt'])['model']}
    assert data['references']['judge'] == {'provider': 'groq', 'model': 'judge-model'}
    assert data['references']['relationships'] == [
        {'id': str(relationship.id), 'participants': ['陈默', '林宇'], 'priority': 1},
    ]
    assert data['warnings'] == []

    saved = ConsistencyScore.objects.get(id=data['evaluation_id'])
    assert saved.character == author.character and saved.au_mod == au
    assert (saved.schema_version, saved.legacy_path, saved.excluded_from_calibration) == (1, 'none', False)
    assert (saved.generation_provider, saved.judge_provider, saved.judge_model) == ('gemini', 'groq', 'judge-model')
    assert saved.total_score == 7.7 and saved.score == 7
    assert saved.judge_prompt_version == 'eval007-v2'
    assert [r['rid'] for r in saved.requirements][:3] == ['Y1', 'Y2', 'P1']
    assert saved.generation_log.generation_id == uuid.UUID(done['generationId'])
    assert saved.judge_call_log.feature == 'consistency_check'
    assert saved.final_score == 7.7


@pytest.mark.django_db
def test_notes_follow_the_requested_interface_language(api_client, monkeypatch, author):
    """UX-012：说明跟评估当时的界面语言；提示词里每处要模型写文字的地方都写明语言。"""
    done = _generate(api_client, monkeypatch, author.character)
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done, noteLanguage='en')

    assert response.status_code == 200, response.data
    call = judge.complete_calls[0]
    assert '用一句英文（English）写原因，不超过 40 个英文单词' in call.system_prompt
    assert '每条写编号和一句英文（English）原因' in call.system_prompt
    assert '所有 note 一律用英文（English）写' in call.system_prompt
    assert '"note":"reason"' in call.system_prompt
    assert '中文' not in call.system_prompt
    assert '所有 note 用英文（English）写；quotes 照抄待评文本原文，不翻译。' in call.user_prompt
    assert response.data['note_language'] == 'en'
    saved = ConsistencyScore.objects.get(id=response.data['evaluation_id'])
    assert saved.reference_status['note_language'] == 'en'
    assert saved.judge_prompt_version == 'eval007-v2'


@pytest.mark.django_db
@pytest.mark.parametrize('extra', [{}, {'noteLanguage': 'fr'}, {'noteLanguage': ['en']}])
def test_notes_default_to_chinese_without_a_known_interface_language(api_client, monkeypatch, author, extra):
    """旧前端不带 noteLanguage；不认识的取值也按中文，不报错。"""
    done = _generate(api_client, monkeypatch, author.character, language='en')
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done, **extra)

    assert response.status_code == 200, response.data
    call = judge.complete_calls[0]
    assert '用一句简体中文写原因，不超过 60 字' in call.system_prompt
    assert '所有 note 一律用简体中文写' in call.system_prompt
    assert '"note":"原因"' in call.system_prompt
    assert 'English' not in call.system_prompt
    assert '所有 note 用简体中文写' in call.user_prompt
    assert response.data['note_language'] == 'zh'


@pytest.mark.django_db
def test_item_results_carry_the_requirement_values(api_client, monkeypatch, author):
    """UX-012：前端按界面语言写标签，需要这条要求读取的原始取值；text 仍是中文模板。"""
    relationship = Relationship.objects.create(owner=author.user, overall_tone='互相信任')
    RelationshipMembership.objects.create(
        relationship=relationship, character=author.character,
        nicknames_for_others=[{'calls': '林宇', 'as': ['阿宇']}],
    )
    RelationshipMembership.objects.create(relationship=relationship, character=author.partner)
    done = _generate(api_client, monkeypatch, author.character, relationships=[relationship])
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done)

    entries = {e['rid']: e for e in response.data['item_results'] + response.data['red_lines']}
    assert (entries['P1']['field'], entries['P1']['values'], entries['P1']['text']) == (
        'quick_labels', {'content': '冷静'}, '性格标签：冷静',
    )
    assert entries['R2']['values'] == {'calls': '林宇', 'as': ['阿宇']}
    assert entries['F1']['values'] == {'content': '迁怒无辜'}
    assert entries['S1']['values'] == {'value': '档案室'}
    assert entries['Y1']['values'] == {'lang': 'zh'}
    saved = ConsistencyScore.objects.get(id=response.data['evaluation_id'])
    assert saved.item_results[0]['values'] == entries[saved.item_results[0]['rid']]['values']


@pytest.mark.django_db
def test_response_keys_are_camel_cased_and_dynamic_data_uses_object_lists(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    body = json.loads(_evaluate(api_client, done).content)
    assert {'evaluationId', 'schemaVersion', 'totalScore', 'itemResults', 'redLines', 'lengthCheck'} <= set(body)
    assert isinstance(body['dimensions'], list) and isinstance(body['itemResults'], list)
    assert body['references']['scene'] == {'location': '档案室', 'intent': '交换线索', 'desiredLength': 'short'}


@pytest.mark.django_db
@pytest.mark.parametrize('mutate,code,status', [
    (lambda token: token[:-2] + ('AA' if token[-2:] != 'AA' else 'BB'), 'receipt_invalid', 400),
    (lambda token: '', 'receipt_invalid', 400),
])
def test_tampered_receipt_is_rejected(api_client, monkeypatch, author, mutate, code, status):
    done = _generate(api_client, monkeypatch, author.character)
    judge = _use_judge(monkeypatch, JudgeProvider())
    response = _evaluate(api_client, done, receipt=mutate(done['receipt']))
    assert (response.status_code, response.data['code']) == (status, code)
    assert judge.complete_calls == []


@pytest.mark.django_db
def test_receipt_for_another_generation_or_changed_text_is_rejected(api_client, monkeypatch, author):
    first = _generate(api_client, monkeypatch, author.character)
    second = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))

    swapped = _evaluate(api_client, {**second, 'receipt': first['receipt']})
    assert (swapped.status_code, swapped.data['code']) == (409, 'receipt_mismatch')
    edited = _evaluate(api_client, first, text=TEXT + '作者补了一句。')
    assert (edited.status_code, edited.data['code']) == (409, 'receipt_mismatch')
    # 只差首尾空白和换行写法：仍是同一段正文
    same = _evaluate(api_client, first, text='\r\n' + TEXT + '  ')
    assert same.status_code == 200 and same.data['verified'] is True


@pytest.mark.django_db
def test_expired_receipt_is_rejected(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider())
    real_time = signing.time.time
    monkeypatch.setattr(signing.time, 'time', lambda: real_time() + 8 * 24 * 3600)
    response = _evaluate(api_client, done)
    assert (response.status_code, response.data['code']) == (400, 'receipt_invalid')


@pytest.mark.django_db
def test_null_receipt_and_unknown_version_take_the_unverified_legacy_path(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'), ('P2', 'met'))))
    legacy = {'characterId': str(author.character.id), 'sceneInput': SCENE, 'outputLanguage': 'zh'}

    issue_failed = _evaluate(api_client, done, receipt=None, **legacy)
    assert issue_failed.status_code == 200
    assert (issue_failed.data['verified'], issue_failed.data['legacy_path']) == (False, 'issue_failed')
    assert issue_failed.data['warnings'][0] == {'code': 'unverified', 'legacy_path': 'issue_failed'}

    payload = load_receipt(done['receipt'])
    newer = signing.dumps({**payload, 'v': 2}, salt=RECEIPT_SALT, compress=True)
    unknown = _evaluate(api_client, done, receipt=newer, **legacy)
    assert unknown.data['legacy_path'] == 'unknown_version'

    saved = ConsistencyScore.objects.get(id=unknown.data['evaluation_id'])
    assert saved.excluded_from_calibration is True
    assert saved.generation_provider is None and saved.generation_model == 'fake'


@pytest.mark.django_db
def test_character_deleted_after_generation(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    BaseCard.objects.filter(id=author.character.id).delete()
    _use_judge(monkeypatch, JudgeProvider())
    response = _evaluate(api_client, done)
    assert (response.status_code, response.data['code']) == (404, 'character_not_found')


@pytest.mark.django_db
def test_items_changed_added_or_deleted_after_generation_are_not_scored(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    author.character.quick_labels = [
        {'id': 'q-calm', 'content': '冷静到冷漠'},        # 改过
        {'content': '新加的标签'},                         # 新增
    ]                                                      # q-soft 被删
    author.character.save()
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('S1', 'met'))))

    response = _evaluate(api_client, done)

    assert response.status_code == 200
    prompt = judge.complete_calls[0].user_prompt
    assert '冷静到冷漠' not in prompt and '新加的标签' not in prompt
    reasons = {e['text']: e['reason'] for e in response.data['item_results']}
    assert reasons['性格标签：冷静到冷漠'] == 'changed_after_generation'
    assert reasons['性格标签：新加的标签'] == 'added_after_generation'
    warnings = {w['code']: w for w in response.data['warnings']}
    assert warnings['requirements_changed']['count'] == 2
    assert warnings['requirements_deleted']['items'] == [
        {'source': 'card', 'field': 'quick_labels', 'dimension': 'character'},
    ]
    character = _dimension(response, 'character')
    assert (character['status'], character['k'], character['n']) == ('not_evaluated', 0, 2)
    assert response.data['total_score'] is None


@pytest.mark.django_db
def test_au_deleted_after_generation(api_client, monkeypatch, author):
    au = AUMod.objects.create(
        character=author.character, au_name='AU', setting='末日',
        forbidden_behaviors=[{'id': 'au-fb', 'content': '抛弃队友'}],
    )
    done = _generate(api_client, monkeypatch, author.character, au=au)
    au.delete()
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('S1', 'met'), ('F1', 'not_violated'))))

    response = _evaluate(api_client, done)

    assert response.status_code == 200
    assert '［角色言行］' not in judge.complete_calls[0].user_prompt
    character = _dimension(response, 'character')
    assert (character['status'], character['reason']) == ('not_evaluated', 'au_deleted')
    warnings = {w['code']: w for w in response.data['warnings']}
    assert 'au_deleted' in warnings
    assert {'source': 'au', 'field': 'forbidden_behaviors', 'dimension': 'red_lines'} in warnings['requirements_deleted']['items']
    assert response.data['references']['au'] is None


@pytest.mark.django_db
def test_au_selected_but_not_used_is_flagged(api_client, monkeypatch, author):
    foreign = AUMod.objects.create(character=author.partner, au_name='别人的 AU')
    done = _generate(api_client, monkeypatch, author.character, au=foreign)
    assert load_receipt(done['receipt'])['au'] is None
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done, auModId=str(foreign.id))
    assert {'code': 'au_not_used'} in response.data['warnings']


@pytest.mark.django_db
def test_relationship_deleted_after_generation(api_client, monkeypatch, author):
    relationship = Relationship.objects.create(owner=author.user, overall_tone='旧关系')
    RelationshipMembership.objects.create(relationship=relationship, character=author.character)
    RelationshipMembership.objects.create(relationship=relationship, character=author.partner)
    done = _generate(api_client, monkeypatch, author.character, relationships=[relationship])
    relationship_id = str(relationship.id)
    relationship.delete()
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))

    response = _evaluate(api_client, done)

    warnings = {w['code']: w for w in response.data['warnings']}
    assert warnings['relationship_deleted']['ids'] == [relationship_id]
    assert warnings['requirements_deleted']['items'] == [
        {'source': f'relationship:{relationship_id}', 'field': 'overall_tone', 'dimension': 'relationship'},
    ]
    assert '旧关系' not in judge.complete_calls[0].user_prompt
    # 方案 §5.2：生成时有的关系被删，是“已删除，未评估”，不是“没有关系”
    assert _dimension(response, 'relationship')['status'] == 'not_evaluated'
    assert _dimension(response, 'relationship')['reason'] == 'deleted_after_generation'


@pytest.mark.django_db
def test_card_items_cleared_after_generation_are_not_evaluated(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    author.character.quick_labels = []
    author.character.forbidden_behaviors = []
    author.character.save()
    _use_judge(monkeypatch, JudgeProvider(judge_json(('S1', 'met'), ('G1', 'met'), ('Y1', 'met'), ('Y2', 'met'))))

    response = _evaluate(api_client, done)

    assert response.status_code == 200
    for name in ('character', 'red_lines'):
        assert _dimension(response, name)['status'] == 'not_evaluated'
        assert _dimension(response, name)['reason'] == 'deleted_after_generation'
    assert response.data['total_score'] is None
    deleted = {w['code']: w for w in response.data['warnings']}['requirements_deleted']
    assert deleted['count'] == 3


@pytest.mark.django_db
def test_relationship_order_follows_the_receipt_after_member_count_changes(api_client, monkeypatch, author):
    third = BaseCardFactory(owner=author.user, name='第三人')
    extra_a = BaseCardFactory(owner=author.user, name='路人甲')
    extra_b = BaseCardFactory(owner=author.user, name='路人乙')
    shared = [{'content': '共同标签'}]
    trio = Relationship.objects.create(owner=author.user, overall_tone='三人组')
    for member in (author.character, author.partner, third):
        RelationshipMembership.objects.create(
            relationship=trio, character=member, quick_labels=shared if member == author.character else [],
        )
    quartet = Relationship.objects.create(owner=author.user, overall_tone='四人组')
    for member in (author.character, author.partner, extra_a, extra_b):
        RelationshipMembership.objects.create(
            relationship=quartet, character=member, quick_labels=shared if member == author.character else [],
        )
    done = _generate(api_client, monkeypatch, author.character, relationships=[quartet, trio])
    assert load_receipt(done['receipt'])['rels'] == [str(trio.id), str(quartet.id)]

    # 四人组删掉两张角色卡后只剩两人；按人数重排会让它排到三人组前面，先占用“共同标签”
    extra_a.delete()
    extra_b.delete()
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done)

    assert response.status_code == 200
    assert not [w for w in response.data['warnings'] if w['code'].startswith('requirements_')]
    assert [r['id'] for r in response.data['references']['relationships']] == [str(trio.id), str(quartet.id)]


@pytest.mark.django_db
def test_compare_version_change_only_keeps_scene_and_system_items(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    payload = load_receipt(done['receipt'])
    older = signing.dumps({**payload, 'req_v': 0}, salt=RECEIPT_SALT, compress=True)
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('S1', 'met'), ('G1', 'met'))))

    response = _evaluate(api_client, {**done, 'receipt': older})

    assert response.status_code == 200
    assert {'code': 'compare_version_changed'} in response.data['warnings']
    assert '冷静' not in judge.complete_calls[0].user_prompt
    assert _dimension(response, 'scene')['score'] == 10
    assert set(_rids(response, reason='compare_version_changed')) == {'P1', 'P2', 'F1'}


@pytest.mark.django_db
def test_old_frontend_without_character_items_gets_legacy_error_without_a_model_call(
    api_client, monkeypatch, author,
):
    bare = BaseCardFactory(owner=author.user)
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    judge = _use_judge(monkeypatch, JudgeProvider())
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(bare.id),
    }, format='json')
    assert (response.status_code, response.data['code']) == (422, 'legacy_evaluation_unavailable')
    assert judge.complete_calls == []


@pytest.mark.django_db
def test_old_frontend_gets_legacy_error_when_character_ends_up_unscored(api_client, monkeypatch, author):
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'not_triggered'), ('P2', 'unclear'))))
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(author.character.id),
    }, format='json')
    assert (response.status_code, response.data['code']) == (422, 'legacy_evaluation_unavailable')
    assert len(judge.complete_calls) == 1
    assert not ConsistencyScore.objects.exists()


@pytest.mark.django_db
def test_old_frontend_without_scene_marks_scene_dimensions_unevaluated(api_client, monkeypatch, author):
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'), ('P2', 'met'), ('F1', 'not_violated'))))
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(author.character.id),
    }, format='json')
    assert response.status_code == 200
    assert response.data['score'] == 10 and response.data['reasoning'].startswith('总分 10.0')
    for name in ('scene', 'plot'):
        assert (_dimension(response, name)['status'], _dimension(response, name)['reason']) == ('not_evaluated', 'no_scene')
    assert response.data['length_check'] == {'status': 'not_evaluated', 'reason': 'no_scene'}
    codes = [w['code'] for w in response.data['warnings']]
    assert codes == ['unverified', 'no_scene', 'no_language']


@pytest.mark.django_db
def test_legacy_au_of_another_character_or_missing_au(api_client, monkeypatch, author):
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    foreign = AUMod.objects.create(character=author.partner, au_name='别人的', setting='不该出现')
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    base = {'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(author.character.id)}

    other = api_client.post('/api/evaluation/score/', data={**base, 'auModId': str(foreign.id)}, format='json')
    assert other.status_code == 200
    assert {'code': 'au_not_of_character'} in other.data['warnings']
    assert '不该出现' not in judge.complete_calls[0].user_prompt

    missing = {**base, 'auModId': str(uuid.uuid4())}
    old = api_client.post('/api/evaluation/score/', data=missing, format='json')
    assert (old.status_code, old.data['code']) == (422, 'legacy_evaluation_unavailable')
    new = api_client.post('/api/evaluation/score/', data={**missing, 'clientContract': 1}, format='json')
    assert new.status_code == 200
    assert _dimension(new, 'character')['reason'] == 'au_deleted'
    assert new.data['total_score'] is None and new.data['score'] is None
    assert ConsistencyScore.objects.get(id=new.data['evaluation_id']).final_score is None


@pytest.mark.django_db
def test_nothing_to_evaluate(api_client, monkeypatch, author):
    bare = BaseCardFactory(owner=author.user)
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    judge = _use_judge(monkeypatch, JudgeProvider())
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(bare.id),
        'sceneInput': {'perspective': '第一人称'}, 'clientContract': 1,
    }, format='json')
    assert (response.status_code, response.data['code']) == (422, 'nothing_to_evaluate')
    assert judge.complete_calls == []


@pytest.mark.django_db
@pytest.mark.parametrize('generation_id', ['not-a-uuid', '123', 'g' * 36])
def test_invalid_generation_id_returns_400(api_client, author, generation_id):
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': generation_id, 'generatedText': TEXT, 'characterId': str(author.character.id),
    }, format='json')
    assert (response.status_code, response.data['code']) == (400, 'invalid_generation_id')


@pytest.mark.django_db
@pytest.mark.parametrize('feature,status', [('consistency_check', 'success'), ('character_generate', 'error')])
def test_only_successful_generation_logs_can_be_evaluated(api_client, author, feature, status):
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature=feature,
        model='fake', latency_ms=1, status=status,
    )
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(author.character.id),
    }, format='json')
    assert (response.status_code, response.data['code']) == (404, 'generation_not_found')


@pytest.mark.django_db
def test_other_users_generation_cannot_be_evaluated(api_client, monkeypatch, author, user_factory):
    done = _generate(api_client, monkeypatch, author.character)
    api_client.force_authenticate(user=user_factory())
    response = _evaluate(api_client, done)
    assert (response.status_code, response.data['code']) == (404, 'generation_not_found')


@pytest.mark.django_db
@pytest.mark.parametrize('finish_reason', ['length', 'MAX_TOKENS'])
def test_truncated_judge_output_fails_without_saving(api_client, monkeypatch, author, finish_reason):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met')), finish_reason=finish_reason))
    response = _evaluate(api_client, done)
    assert (response.status_code, response.data['code']) == (500, 'evaluation_truncated')
    assert not ConsistencyScore.objects.exists()
    assert LlmCallLog.objects.filter(feature='consistency_check').count() == 1


@pytest.mark.django_db
def test_red_line_violation_caps_the_total(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(
        ('P1', 'met'), ('P2', 'met'), ('S1', 'met'), ('G1', 'met'),
        ('F1', 'violated', ['我不会走'], '迁怒'),
    )))
    response = _evaluate(api_client, done)
    assert response.data['total_score'] == 3.0
    assert response.data['basis']['capped_by'] == ['F1'] and response.data['basis']['uncapped_total'] == 10.0
    quote = response.data['red_lines'][0]['quotes'][0]
    assert TEXT[quote['start']:quote['end']] == '我不会走'


@pytest.mark.django_db
def test_evaluation_is_rate_limited(api_client, monkeypatch, author):
    for _ in range(10):
        assert is_rate_limited('evaluate', author.user.id) is False
    judge = _use_judge(monkeypatch, JudgeProvider())
    response = _evaluate(api_client, None, characterId=str(author.character.id), generationId=str(uuid.uuid4()))
    assert (response.status_code, response.data['code']) == (429, 'rate_limited')
    assert judge.complete_calls == []
    # 生成接口的计数独立
    assert is_rate_limited('generate', author.user.id) is False


@pytest.mark.django_db
def test_repeated_evaluations_of_one_generation_are_all_allowed(api_client, monkeypatch, author):
    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    for _ in range(3):
        assert _evaluate(api_client, done).status_code == 200
    assert ConsistencyScore.objects.count() == 3


@pytest.mark.django_db
def test_request_without_receipt_or_character_is_missing_fields(api_client, author):
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(uuid.uuid4()), 'generatedText': TEXT,
    }, format='json')
    assert (response.status_code, response.data['code']) == (400, 'missing_required_fields')


@pytest.mark.django_db
def test_malformed_legacy_au_id_counts_as_missing_au(api_client, monkeypatch, author):
    log = LlmCallLog.objects.create(
        user=author.user, generation_id=uuid.uuid4(), feature='character_generate',
        model='fake', latency_ms=1, status='success',
    )
    _use_judge(monkeypatch, JudgeProvider(judge_json(('S1', 'met'))))
    response = api_client.post('/api/evaluation/score/', data={
        'generationId': str(log.generation_id), 'generatedText': TEXT, 'characterId': str(author.character.id),
        'auModId': 'not-a-uuid', 'clientContract': 1,
    }, format='json')
    assert response.status_code == 200
    assert {'code': 'au_deleted'} in response.data['warnings']


@pytest.mark.django_db
def test_uninjected_patterns_are_marked_in_the_judge_prompt(api_client, monkeypatch, author):
    author.character.behavioral_patterns = [
        {'id': f'p{i}', 'trigger': {'immediate': f'触发{i}'}, 'response': {'immediate': f'反应{i}'}}
        for i in range(6)
    ]
    author.character.save()
    done = _generate(api_client, monkeypatch, author.character)
    judge = _use_judge(monkeypatch, JudgeProvider(judge_json(('P1', 'met'))))
    response = _evaluate(api_client, done)
    prompt = judge.complete_calls[0].user_prompt
    assert '（平台未注入）行为模式：触发“触发5”时，当下“反应5”' in prompt
    assert '（平台未注入）行为模式：触发“触发4”' not in prompt
    assert response.data['basis']['not_injected']['n'] == 0  # 模型没有回答这条


@pytest.mark.django_db
def test_judge_call_failures(api_client, monkeypatch, author):
    from generation.providers.base import ProviderError

    done = _generate(api_client, monkeypatch, author.character)
    _use_judge(monkeypatch, JudgeProvider())

    def crash(self, *args, **kwargs):
        raise RuntimeError('secret detail')

    monkeypatch.setattr(JudgeProvider, 'complete', crash)
    crashed = _evaluate(api_client, done)
    assert (crashed.status_code, crashed.data['code']) == (500, 'generation_failed')

    def quota(self, *args, **kwargs):
        raise ProviderError('quota', code='provider_quota_exceeded', http_status=429)

    monkeypatch.setattr(JudgeProvider, 'complete', quota)
    limited = _evaluate(api_client, done)
    assert (limited.status_code, limited.data['code']) == (429, 'provider_quota_exceeded')
    assert not ConsistencyScore.objects.exists()

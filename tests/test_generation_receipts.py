"""EVAL-007 §4.1 回执：签名、篡改、salt、过期、版本、正文规范化与大小。"""

import hashlib
import time

import pytest
from django.core import signing

from generation.prompt import build_prompt_with_requirements
from generation.receipts import (
    RECEIPT_MAX_AGE_SECONDS,
    RECEIPT_SALT,
    build_receipt_payload,
    load_receipt,
    normalize_scene,
    sign_receipt,
    text_fingerprint,
)
from tests.test_generation_prompt_snapshot import FULL_SCENE, _case_rich


def _payload(**overrides):
    payload = {'v': 1, 'gid': 'g', 'cid': 'c', 'au': None, 'rels': [], 'scene': {}}
    payload.update(overrides)
    return payload


def test_round_trip_and_fixed_salt():
    token = sign_receipt(_payload())
    assert RECEIPT_SALT == 'evaluation-receipt'
    assert load_receipt(token) == _payload()
    # salt 不同（例如误加版本号）一定验签失败
    with pytest.raises(signing.BadSignature):
        signing.loads(token, salt='evaluation-receipt-v2')


def test_tampered_receipt_is_rejected():
    token = sign_receipt(_payload())
    head, sig = token.rsplit(':', 1)
    forged = signing.dumps(_payload(gid='other'), salt=RECEIPT_SALT, compress=True)
    with pytest.raises(signing.BadSignature):
        load_receipt(forged.rsplit(':', 1)[0] + ':' + sig)
    with pytest.raises(signing.BadSignature):
        load_receipt(head + ':' + ('A' if sig[0] != 'A' else 'B') + sig[1:])
    with pytest.raises(signing.BadSignature):
        load_receipt('not-a-receipt')


def test_receipt_signed_with_another_secret_is_rejected(settings):
    token = sign_receipt(_payload())
    settings.SECRET_KEY = 'another-secret-key-for-this-test-only'
    with pytest.raises(signing.BadSignature):
        load_receipt(token)


def test_expired_receipt_is_rejected(monkeypatch):
    real_time = time.time()
    monkeypatch.setattr(signing.time, 'time', lambda: real_time - RECEIPT_MAX_AGE_SECONDS - 5)
    token = sign_receipt(_payload())
    monkeypatch.setattr(signing.time, 'time', lambda: real_time)
    with pytest.raises(signing.SignatureExpired):
        load_receipt(token)


def test_receipt_just_inside_max_age_is_accepted(monkeypatch):
    real_time = time.time()
    monkeypatch.setattr(signing.time, 'time', lambda: real_time - RECEIPT_MAX_AGE_SECONDS + 60)
    token = sign_receipt(_payload())
    monkeypatch.setattr(signing.time, 'time', lambda: real_time)
    assert load_receipt(token)['gid'] == 'g'


def test_unknown_version_still_loads_so_the_evaluator_can_decide():
    assert load_receipt(sign_receipt(_payload(v=99)))['v'] == 99


def test_non_object_payload_is_rejected():
    with pytest.raises(signing.BadSignature):
        load_receipt(signing.dumps(['x'], salt=RECEIPT_SALT, compress=True))


@pytest.mark.parametrize('text,expected', [
    ('a\r\nb', 'a\nb'),
    ('a\rb', 'a\nb'),
    ('  \n正文😀\t \n', '正文😀'),
    ('', ''),
])
def test_text_fingerprint_normalizes_newlines_and_outer_whitespace(text, expected):
    assert text_fingerprint(text) == hashlib.sha256(expected.encode('utf-8')).hexdigest()


def test_text_fingerprint_keeps_inner_whitespace_and_content_differences():
    assert text_fingerprint('a b') != text_fingerprint('a  b')
    assert text_fingerprint('a\n\nb') != text_fingerprint('a\nb')


def test_normalize_scene_keeps_only_requirement_fields_with_values():
    assert normalize_scene({
        'location': '天台',
        'characters': [],
        'tone': '',
        'desired_length': 'huge',
        'extra': 'x',
    }) == {'location': '天台', 'desired_length': 'huge'}


def test_rich_receipt_size_stays_small():
    character, au, context = _case_rich()
    _, _, requirements = build_prompt_with_requirements(
        character, au, FULL_SCENE, None, effective_context=context,
    )
    payload = build_receipt_payload(
        generation_id='00000000-0000-0000-0000-000000000000',
        character_id='00000000-0000-0000-0000-000000000001',
        au_mod_id='00000000-0000-0000-0000-000000000002',
        relationship_ids=context.active_relationship_ids,
        scene_input=FULL_SCENE,
        requirements=requirements,
        provider='gemini',
        model='m',
        text='正文' * 2000,
    )
    token = sign_receipt(payload)
    assert load_receipt(token) == payload
    # 40 条左右的清单：一行 SSE 远低于常见代理的行长限制
    assert len(token) < 6000, len(token)

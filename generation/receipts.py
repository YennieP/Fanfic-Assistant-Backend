"""生成回执（EVAL-007 方案 §4.1）。

生成结束时把“这次生成实际用了什么”签名后放进 SSE ``done`` 事件的 ``receipt`` 字段，
评估时据此读取角色、AU、关系、场景和语言，并核对正文没有被换掉。

- 用 ``django.core.signing`` 签名，salt 固定为 ``evaluation-receipt``，不带版本号；
  版本只放在载荷的 ``v`` 里，先验签、再看版本。
- 只防篡改，不加密：载荷里的场景文字对持有回执的人可见（回执只发给生成者本人）。
- 有效期 7 天，由签名自带的时间戳判断。
- 不写数据库。
"""

from __future__ import annotations

import hashlib

from django.core import signing

from .requirements import SCENE_FIELDS, RequirementList

RECEIPT_SALT = 'evaluation-receipt'
RECEIPT_VERSION = 1
RECEIPT_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def normalize_scene(scene_input: dict) -> dict:
    """只保留要求清单读取的场景字段，丢掉空值。按它重建的清单与生成时相同。"""
    return {
        field: scene_input[field]
        for field in SCENE_FIELDS
        if scene_input.get(field)
    }


def normalize_text(text: str) -> str:
    return text.replace('\r\n', '\n').replace('\r', '\n').strip()


def text_fingerprint(text: str) -> str:
    """正文指纹：换行统一为 ``\\n``、去掉首尾空白后的 SHA-256。"""
    return hashlib.sha256(normalize_text(text).encode('utf-8')).hexdigest()


def build_receipt_payload(
    *,
    generation_id,
    character_id,
    au_mod_id,
    relationship_ids,
    scene_input: dict,
    requirements: RequirementList,
    provider: str,
    model: str,
    text: str,
) -> dict:
    return {
        'v': RECEIPT_VERSION,
        'gid': str(generation_id),
        'cid': str(character_id),
        'au': str(au_mod_id) if au_mod_id else None,
        'rels': [str(relationship_id) for relationship_id in relationship_ids],
        'scene': normalize_scene(scene_input),
        'lang': requirements.output_language,
        'prov': provider,
        'model': model,
        'req_v': requirements.compare_version,
        'req_fp': requirements.fingerprint(),
        'text_fp': text_fingerprint(text),
    }


def sign_receipt(payload: dict) -> str:
    return signing.dumps(payload, salt=RECEIPT_SALT, compress=True)


def load_receipt(token: str) -> dict:
    """验签并返回载荷。签名不对或已过期时抛 ``signing.BadSignature``（过期是其子类）。

    不检查 ``v``：版本不认识时怎么处理由评估端决定（方案 §4.2）。
    """
    payload = signing.loads(token, salt=RECEIPT_SALT, max_age=RECEIPT_MAX_AGE_SECONDS)
    if not isinstance(payload, dict):
        raise signing.BadSignature('receipt payload is not an object')
    return payload

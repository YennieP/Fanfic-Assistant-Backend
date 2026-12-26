from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import logging
from typing import Generator, Literal, Union


def close_provider_resource(resource) -> None:
    """Best-effort explicit cleanup; never replace a result or the primary error."""
    try:
        close = getattr(resource, 'close', None)
        if close is not None:
            close()
    except Exception as exc:
        logging.getLogger(__name__).warning(
            'Provider resource close failed type=%s', type(exc).__name__,
        )


@dataclass(frozen=True)
class ResponseMetadata:
    """Optional reported facts, distinct from legacy requested model/counts.

    Missing counts remain unknown. Auxiliary metadata does not redefine the
    existing completion/usage value equality or any provider's DB fields.
    """
    model_version: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    candidate_tokens: int | None = None
    thoughts_tokens: int | None = None
    total_tokens: int | None = None


@dataclass
class UsageInfo:
    model: str
    prompt_tokens: int
    completion_tokens: int
    metadata: ResponseMetadata | None = field(default=None, compare=False)


@dataclass
class CompleteResult:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    # Optional internal termination metadata. Existing consumers keep their
    # result/token semantics; tag inference alone uses it to reject truncation.
    finish_reason: str | None = None
    metadata: ResponseMetadata | None = field(default=None, compare=False)


def completion_finish_reason(reason) -> str | None:
    """Preserve SDK strings/enums; absent metadata is unknown, not success."""
    if reason is None:
        return None
    value = getattr(reason, 'value', reason)
    return value if isinstance(value, str) else 'UNKNOWN'


CompletionResponseFormat = Literal['json', 'text']
ReasoningEffort = Literal['low', 'medium', 'high']


@dataclass(frozen=True)
class CompletionOptions:
    """Caller-owned options for one synchronous completion request."""

    response_format: CompletionResponseFormat
    max_tokens: int = 2000
    reasoning_effort: ReasoningEffort | None = None

    def __post_init__(self):
        if self.response_format not in ('json', 'text'):
            raise ValueError('response_format must be json or text')
        if self.max_tokens <= 0:
            raise ValueError('max_tokens must be positive')
        if self.reasoning_effort not in (None, 'low', 'medium', 'high'):
            raise ValueError('unsupported reasoning_effort')


class ProviderError(Exception):
    """
    用户可读的 provider 业务错误。

    code 字段为机器可读的错误类型标识，由前端通过 i18n 表映射为对应语言的展示文案。
    message 必须是固定的安全描述，可用于服务端日志和非 SSE `detail`；
    不得包含 vendor response body、request ID 或用户标识。

    当前错误码：
      provider_key_invalid   — API Key 无效（401）
      provider_payment_required      — 账户没有可用额度或计费权限（402）
      provider_rate_limit             — 请求频率或额度受限（429）
      provider_model_unavailable      — 当前配置的模型不存在或不可用（404）
      provider_disabled               — 服务商被项目暂时下线
      provider_timeout                — provider 超时
      provider_connection_failed      — provider 连接失败
      provider_temporarily_unavailable — 其他安全归一化的上游错误
      generation_truncated            — 写作流式输出达到长度上限，正文未完成（目前只有 Anthropic）
      generation_failed               — 非预期技术异常（兜底，由 views.py 使用）

    与普通 Exception 的区别：
      ProviderError → views.py 用 logger.warning，SSE error 携带 code
      Exception     → 只记录异常类型，SSE error 使用 generation_failed 兜底
    """

    def __init__(self, message: str, code: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def safe_error_summary(exc: Exception) -> str:
    """Return a persistence-safe error label without vendor response bodies."""
    if isinstance(exc, ProviderError):
        return exc.code
    return 'generation_failed'


class BaseProvider(ABC):
    # Scaffold: 能力标志（architecture.md LLM Provider 设计）
    # 子类按实际能力覆盖，避免到处写 if provider == 'gemini' 的 hardcode 判断
    supports_video: bool = False
    supports_embedding: bool = False

    def __init__(self, api_key: str):
        self.api_key = api_key

    @abstractmethod
    def stream(
        self, system_prompt: str, user_prompt: str
    ) -> Generator[Union[str, UsageInfo], None, None]:
        ...

    @abstractmethod
    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        options: CompletionOptions,
    ) -> CompleteResult:
        """
        非流式一次性调用。响应格式与可选 reasoning 强度由调用方显式声明。
        """
        ...

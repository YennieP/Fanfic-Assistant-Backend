import time
import logging
import anthropic as anthropic_sdk
from .base import (
    BaseProvider,
    CompleteResult,
    CompletionOptions,
    ProviderError,
    UsageInfo,
    completion_finish_reason,
)
from .catalog import get_provider_definition

logger = logging.getLogger(__name__)

# 值得重试的 HTTP 状态码：
# 500 = 内部服务器错误（瞬发）
# 529 = Anthropic 特有过载状态，官方建议短暂等待后重试
_RETRYABLE_STATUS = {500, 529}

# 写作流式生成的输出上限，与 Gemini / Groq / Cerebras 一致。
# 按实际输出计费，上限本身不增加成本；碰到上限时由 stop_reason 报“未完成”。
_STREAM_MAX_TOKENS = 4000


def _require_complete_stream(final, model: str) -> None:
    """正文已全部输出后检查结束原因：截断和拒答不能当作完整正文。

    end_turn / stop_sequence 是正常结束；缺失的结束原因按未知放行（与 Gemini 一致）。
    日志只记结束原因和 token 数，不记正文。
    """
    stop_reason = getattr(final, 'stop_reason', None)
    if stop_reason not in ('max_tokens', 'refusal'):
        return
    usage = getattr(final, 'usage', None)
    logger.warning(
        'Anthropic stream stopped early stop_reason=%s model=%s output_tokens=%s max_tokens=%d',
        stop_reason, model, getattr(usage, 'output_tokens', None), _STREAM_MAX_TOKENS,
    )
    if stop_reason == 'max_tokens':
        raise ProviderError(
            'Anthropic 输出达到长度上限，正文未完成',
            code='generation_truncated',
            http_status=500,
        )
    raise ProviderError(
        'Anthropic 未返回完整可用的正文，请调整请求后重试',
        code='generation_failed',
        http_status=500,
    )


class AnthropicProvider(BaseProvider):
    MODEL = get_provider_definition('anthropic').model

    def stream(self, system_prompt: str, user_prompt: str):
        """
        重试策略：仅在「尚未开始 yield」阶段重试，最多 1 次。
        一旦开始向前端输出内容（started=True），错误直接向上传播，
        由 views.py 的 except 发出 SSE error 事件。
        """
        client = anthropic_sdk.Anthropic(
            api_key=self.api_key,
            max_retries=0,
        )

        for attempt in range(2):
            started = False
            try:
                with client.messages.stream(
                    model=self.MODEL,
                    max_tokens=_STREAM_MAX_TOKENS,
                    system=system_prompt,
                    messages=[{'role': 'user', 'content': user_prompt}],
                ) as s:
                    for text in s.text_stream:
                        started = True
                        yield text
                    final = s.get_final_message()

                _require_complete_stream(final, self.MODEL)
                yield UsageInfo(
                    model=self.MODEL,
                    prompt_tokens=final.usage.input_tokens,
                    completion_tokens=final.usage.output_tokens,
                )
                return  # 成功完成

            except anthropic_sdk.AuthenticationError:
                raise ProviderError(
                    'Anthropic API Key 无效', code='provider_key_invalid'
                ) from None

            except anthropic_sdk.RateLimitError:
                raise ProviderError(
                    'Anthropic 请求频率超限',
                    code='provider_rate_limit',
                    http_status=429,
                ) from None

            except anthropic_sdk.APIStatusError as e:
                if e.status_code in _RETRYABLE_STATUS and attempt == 0 and not started:
                    logger.warning(
                        'Anthropic status=%s model=%s attempt=%d; retrying',
                        e.status_code, self.MODEL, attempt + 1,
                    )
                    time.sleep(2)
                    continue
                if e.status_code == 404:
                    raise ProviderError(
                        'Anthropic 当前配置的模型不可用',
                        code='provider_model_unavailable',
                        http_status=503,
                    ) from None
                if e.status_code == 402:
                    raise ProviderError(
                        'Anthropic 账户当前没有可用额度',
                        code='provider_payment_required',
                        http_status=402,
                    ) from None
                raise ProviderError(
                    'Anthropic 请求失败，请稍后重试',
                    code='provider_temporarily_unavailable',
                    http_status=503,
                ) from None

            except anthropic_sdk.APITimeoutError:
                if attempt == 0 and not started:
                    logger.warning(
                        'Anthropic timeout model=%s attempt=%d; retrying',
                        self.MODEL, attempt + 1,
                    )
                    continue
                raise ProviderError(
                    'Anthropic 响应超时，请稍后重试',
                    code='provider_timeout',
                    http_status=503,
                ) from None

            except anthropic_sdk.APIConnectionError as e:
                if attempt == 0 and not started:
                    logger.warning(
                        'Anthropic connection error model=%s attempt=%d; retrying',
                        self.MODEL, attempt + 1,
                    )
                    continue
                raise ProviderError(
                    'Anthropic 连接失败，请稍后重试',
                    code='provider_connection_failed',
                    http_status=503,
                ) from None

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        options: CompletionOptions,
    ) -> CompleteResult:
        client = anthropic_sdk.Anthropic(
            api_key=self.api_key,
            max_retries=0,
        )

        for attempt in range(2):
            try:
                msg = client.messages.create(
                    model=self.MODEL,
                    max_tokens=options.max_tokens,
                    system=system_prompt,
                    messages=[{'role': 'user', 'content': user_prompt}],
                )
                return CompleteResult(
                    text=msg.content[0].text,
                    model=self.MODEL,
                    prompt_tokens=msg.usage.input_tokens,
                    completion_tokens=msg.usage.output_tokens,
                    finish_reason=completion_finish_reason(getattr(msg, 'stop_reason', None)),
                )

            except anthropic_sdk.AuthenticationError:
                raise ProviderError(
                    'Anthropic API Key 无效', code='provider_key_invalid'
                ) from None

            except anthropic_sdk.RateLimitError:
                raise ProviderError(
                    'Anthropic 请求频率超限',
                    code='provider_rate_limit',
                    http_status=429,
                ) from None

            except anthropic_sdk.APIStatusError as e:
                if e.status_code in _RETRYABLE_STATUS and attempt == 0:
                    logger.warning(
                        'Anthropic status=%s model=%s attempt=%d; retrying',
                        e.status_code, self.MODEL, attempt + 1,
                    )
                    time.sleep(2)
                    continue
                if e.status_code == 404:
                    raise ProviderError(
                        'Anthropic 当前配置的模型不可用',
                        code='provider_model_unavailable',
                        http_status=503,
                    ) from None
                if e.status_code == 402:
                    raise ProviderError(
                        'Anthropic 账户当前没有可用额度',
                        code='provider_payment_required',
                        http_status=402,
                    ) from None
                raise ProviderError(
                    'Anthropic 请求失败，请稍后重试',
                    code='provider_temporarily_unavailable',
                    http_status=503,
                ) from None

            except anthropic_sdk.APITimeoutError:
                if attempt == 0:
                    logger.warning(
                        'Anthropic timeout model=%s attempt=%d; retrying',
                        self.MODEL, attempt + 1,
                    )
                    continue
                raise ProviderError(
                    'Anthropic 响应超时，请稍后重试',
                    code='provider_timeout',
                    http_status=503,
                ) from None

            except anthropic_sdk.APIConnectionError as e:
                if attempt == 0:
                    logger.warning(
                        'Anthropic connection error model=%s attempt=%d; retrying',
                        self.MODEL, attempt + 1,
                    )
                    continue
                raise ProviderError(
                    'Anthropic 连接失败，请稍后重试',
                    code='provider_connection_failed',
                    http_status=503,
                ) from None

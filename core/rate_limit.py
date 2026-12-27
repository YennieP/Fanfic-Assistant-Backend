"""按用户的简单限流。

已知缺陷（如实记录，修复另立 ToDo）：计数存在 Django cache，生产未配置共享缓存时按进程计数，
多个 worker 实际放行约为 rate × worker 数；get + set 不是原子操作，并发时可能多放行。
"""

from django.core.cache import cache


def is_rate_limited(scope: str, user_id: int, rate: int = 10, period: int = 60) -> bool:
    key = f'ratelimit:{scope}:{user_id}'
    count = cache.get(key, 0)
    if count >= rate:
        return True
    cache.set(key, count + 1, timeout=period)
    return False

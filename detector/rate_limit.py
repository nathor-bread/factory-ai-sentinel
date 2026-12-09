"""LLM 调用全局速率限制器（ModelScope QPM 限流）。

单独成文件的原因：`detector.py` 用 `importlib.util.spec_from_file_location`
加载 `ai_explain.py`，每次调用都会生成**新的模块实例**。
如果把限速器写在 `ai_explain.py` 里，各实例之间不共享状态，
限速就完全失效。本模块以普通 import 加载，同一进程内只有一份实例。

## 为什么不能只靠"降低并发"解决
ModelScope 免费额度按**每分钟请求数（QPM）**限流，超限返回 HTTP 429。
限流看的是时间窗内的请求**总数**，与并发数无关：
  4 路并发 × 每条 8 秒 = 30 QPM，只要额度是 20 QPM 就必然被拒。
而且多个线程各自独立退避会形成"重试风暴"——
4 个线程同时退避、同时重试、同时再被拒，指数退避的收益被并发抵消。

所以采用**全局令牌桶 + 全局冷却**：
  - acquire()：所有线程共享一个最小请求间隔（由 QPM 换算），控制放行速率
  - penalize()：任一线程收到 429，所有线程一起冷却，避免集体撞墙
"""
from __future__ import annotations

import threading
import time


class RateLimitExceeded(RuntimeError):
    """余额耗尽等不可重试的终态错误。"""


class RateLimiter:
    """全局令牌桶 + 429 全局冷却。线程安全。"""

    def __init__(self, qpm: int = 0):
        # qpm<=0 表示不限速（仅保留 429 冷却逻辑）
        self._lock = threading.Lock()
        self._min_interval = 60.0 / qpm if qpm > 0 else 0.0
        self._next_slot = 0.0
        self._cooldown_until = 0.0
        self.quota_exhausted = False   # 余额耗尽（非限流，重试无意义）

    def configure(self, qpm: int) -> None:
        """设置每分钟请求数上限。qpm<=0 关闭速率限制。"""
        with self._lock:
            self._min_interval = 60.0 / qpm if qpm > 0 else 0.0

    def acquire(self) -> None:
        """等待到可以发起下一个请求（阻塞式）。

        余额耗尽时抛出 RateLimitExceeded，不再空等。
        """
        while True:
            with self._lock:
                if self.quota_exhausted:
                    raise RateLimitExceeded("账户余额耗尽，不再发起请求")
                now = time.monotonic()
                wait = max(self._next_slot - now, self._cooldown_until - now, 0.0)
                if wait <= 0:
                    self._next_slot = now + self._min_interval
                    return
            # 分片睡眠，避免冷却延长时睡过头
            time.sleep(min(wait, 2.0))

    def penalize(self, seconds: float = 30.0) -> None:
        """收到 429：全局冷却，所有线程一起等。"""
        with self._lock:
            self._cooldown_until = max(self._cooldown_until,
                                       time.monotonic() + seconds)

    def mark_quota_exhausted(self) -> None:
        """账户余额耗尽——不是限流，重试无意义，立刻停止所有线程。"""
        with self._lock:
            self.quota_exhausted = True
            self._cooldown_until = float("inf")

    @property
    def is_exhausted(self) -> bool:
        return self.quota_exhausted

    def stats(self) -> dict:
        with self._lock:
            now = time.monotonic()
            return {
                "min_interval": round(self._min_interval, 3),
                "cooldown_left": round(max(self._cooldown_until - now, 0.0), 1),
                "quota_exhausted": self.quota_exhausted,
            }


# 进程内单例
RATE_LIMITER = RateLimiter()

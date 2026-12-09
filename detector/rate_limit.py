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
    """令牌桶 + 429 全局冷却。线程安全。

    ## 为什么用令牌桶而不是纯匀速间隔
    实测各端点的限流形态不同：
      - ModelScope：近似严格 QPM，匀速放行即可
      - Agnes：约 2 QPM，但**允许短时突发**
        （实测 15 秒间隔连发 8 条全过；突发连打 5 条也全过；
          连续猛打 8 条后开始 429）
    纯匀速会把 Agnes 的突发能力浪费掉（每次都要干等一个完整间隔），
    令牌桶允许攒额度后短时用掉，更贴合真实限流窗口。
    """

    def __init__(self, qpm: int = 0, burst: int = 1):
        # qpm<=0 表示不限速（仅保留 429 冷却逻辑）
        self._lock = threading.Lock()
        self._rate = qpm / 60.0 if qpm > 0 else 0.0     # 每秒补充的令牌数
        self._burst = max(burst, 1)                      # 桶容量
        self._tokens = float(self._burst)               # 初始满桶
        self._last_refill = time.monotonic()
        self._cooldown_until = 0.0
        self.quota_exhausted = False   # 余额耗尽（非限流，重试无意义）

    def configure(self, qpm: int, burst: int | None = None) -> None:
        """设置每分钟请求数上限与突发容量。qpm<=0 关闭速率限制。"""
        with self._lock:
            self._rate = qpm / 60.0 if qpm > 0 else 0.0
            if burst is not None:
                self._burst = max(burst, 1)
                self._tokens = min(self._tokens, float(self._burst))
            elif qpm > 0:
                self._tokens = min(self._tokens, float(self._burst))

    def _refill_locked(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._last_refill = now
        if self._rate > 0:
            self._tokens = min(float(self._burst), self._tokens + elapsed * self._rate)

    def acquire(self) -> None:
        """等待到可以发起下一个请求（阻塞式）。

        余额耗尽时抛出 RateLimitExceeded，不再空等。
        """
        while True:
            with self._lock:
                if self.quota_exhausted:
                    raise RateLimitExceeded("账户余额耗尽，不再发起请求")
                now = time.monotonic()
                cooldown_wait = self._cooldown_until - now
                if cooldown_wait > 0:
                    wait = cooldown_wait
                elif self._rate <= 0:
                    return                              # 不限速
                else:
                    self._refill_locked()
                    if self._tokens >= 1.0:
                        self._tokens -= 1.0
                        return
                    # 还差多少令牌 → 需要等多久
                    wait = (1.0 - self._tokens) / self._rate
            # 分片睡眠，避免冷却延长时睡过头
            time.sleep(min(max(wait, 0.05), 2.0))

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
                "qpm": round(self._rate * 60, 1),
                "burst": self._burst,
                "tokens": round(self._tokens, 2),
                "cooldown_left": round(max(self._cooldown_until - now, 0.0), 1),
                "quota_exhausted": self.quota_exhausted,
            }


# 进程内单例
RATE_LIMITER = RateLimiter()

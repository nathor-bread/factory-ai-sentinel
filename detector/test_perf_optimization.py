"""AI 解读性能优化回归测试。

固化四类不变量：
  A. thinking 三档控制的请求体构造正确（**按端点适配**，各厂商参数名不同）
  B. 令牌桶限速器行为正确（速率、突发、全局冷却、余额耗尽终态）
  C. 余额耗尽 / Agnes 限流的错误识别正确
  D. 限速器单例共享（ai_explain 被 spec 重复加载仍共享状态）

运行：python detector/test_perf_optimization.py
"""
import sys
import threading
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "detector"))

from rate_limit import RATE_LIMITER, RateLimitExceeded, RateLimiter  # noqa: E402

MODELSCOPE = {"id": "Qwen/Qwen3.8-27B",
               "url": "https://api-inference.modelscope.cn/v1", "apiKey": "k"}
AGNES = {"id": "agnes-3.0-flash",
         "url": "https://apihub.agnes-ai.cn/v1/chat/completions", "apiKey": "k"}


class TestThinkingPayload(unittest.TestCase):
    """A: thinking 控制 → 请求体字段正确（按端点适配）"""

    def _capture(self, model_cfg, **kw):
        """捕获实际发出的请求体"""
        import ai_explain
        captured = {}

        def fake_urlopen(req, timeout=None, context=None):
            import json as _json
            captured.update(_json.loads(req.data.decode()))
            raise RuntimeError("stop_after_capture")

        ai_explain.urllib.request.urlopen = fake_urlopen
        try:
            ai_explain.call_llm([{"role": "user", "content": "x"}], model_cfg, **kw)
        except RuntimeError:
            pass
        return captured

    def test_modelscope_enable_thinking_false(self):
        """ModelScope：enable_thinking=false（7 倍提速的关键）"""
        c = self._capture(MODELSCOPE, enable_thinking=False)
        self.assertIn("enable_thinking", c)
        self.assertFalse(c["enable_thinking"])

    def test_modelscope_thinking_budget(self):
        """ModelScope：thinking_budget，不同时下发 enable_thinking"""
        c = self._capture(MODELSCOPE, thinking_budget=512)
        self.assertEqual(c.get("thinking_budget"), 512)
        self.assertNotIn("enable_thinking", c)

    def test_modelscope_default_omits_fields(self):
        """ModelScope 默认档 → 两个字段都不下发（向后兼容）"""
        c = self._capture(MODELSCOPE)
        self.assertNotIn("enable_thinking", c)
        self.assertNotIn("thinking_budget", c)

    def test_agnes_uses_chat_template_kwargs(self):
        """Agnes：必须用 chat_template_kwargs，enable_thinking 对它无效"""
        c = self._capture(AGNES, enable_thinking=False)
        self.assertEqual(c.get("chat_template_kwargs"), {"enable_thinking": False})
        # 关键：Agnes 不能用 enable_thinking（实测反而触发 reasoning）
        self.assertNotIn("enable_thinking", c)

    def test_agnes_ignores_thinking_budget(self):
        """Agnes 不认 thinking_budget，不下发"""
        c = self._capture(AGNES, thinking_budget=512)
        self.assertNotIn("thinking_budget", c)
        self.assertNotIn("chat_template_kwargs", c)

    def test_agnes_default_omits_fields(self):
        """Agnes 默认档 → 不下发（其默认本就是非思考）"""
        c = self._capture(AGNES)
        self.assertNotIn("enable_thinking", c)
        self.assertNotIn("chat_template_kwargs", c)
        self.assertNotIn("thinking_budget", c)


class TestRateLimiter(unittest.TestCase):
    """B: 令牌桶限速器行为"""

    def test_rate_and_burst_config(self):
        """QPM=4、突发=3 → 桶容量 3，初始满桶"""
        rl = RateLimiter(qpm=4, burst=3)
        s = rl.stats()
        self.assertEqual(s["qpm"], 4)
        self.assertEqual(s["burst"], 3)
        self.assertEqual(s["tokens"], 3.0)

    def test_qpm_zero_disables_rate_limit(self):
        rl = RateLimiter(qpm=0)
        self.assertEqual(rl.stats()["qpm"], 0)
        t0 = time.monotonic()
        for _ in range(5):
            rl.acquire()
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_burst_allows_immediate_requests(self):
        """突发容量内的请求应立即放行（不干等一个完整间隔）"""
        rl = RateLimiter(qpm=4, burst=3)
        t0 = time.monotonic()
        for _ in range(3):
            rl.acquire()
        self.assertLess(time.monotonic() - t0, 0.5,
                        "突发容量内的请求不该被延迟")

    def test_burst_exhausted_then_throttled(self):
        """突发用完后应按速率限速"""
        rl = RateLimiter(qpm=60, burst=2)   # 1 个令牌/秒
        for _ in range(2):
            rl.acquire()
        t0 = time.monotonic()
        rl.acquire()
        self.assertGreaterEqual(time.monotonic() - t0, 0.5,
                                "突发用完后应等待令牌补充")

    def test_global_cooldown_blocks_all_threads(self):
        """429 后全局冷却：其他线程也要等"""
        rl = RateLimiter(qpm=1000)
        rl.penalize(0.5)
        t0 = time.monotonic()
        rl.acquire()
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)

    def test_quota_exhausted_is_terminal(self):
        """余额耗尽是终态：acquire 立即抛错，不阻塞"""
        rl = RateLimiter(qpm=1000)
        rl.mark_quota_exhausted()
        self.assertTrue(rl.is_exhausted)
        with self.assertRaises(RateLimitExceeded):
            rl.acquire()

    def test_singleton_shared_across_modules(self):
        """限速器必须是进程内单例（ai_explain 被 spec 重复加载仍共享）"""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "ai_explain_probe", str(BASE / "detector" / "ai_explain.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIs(mod._RATE_LIMITER, RATE_LIMITER)

    def test_concurrent_acquire_serializes(self):
        """多线程 acquire 不应同时放行（令牌桶真的在限速）"""
        rl = RateLimiter(qpm=600, burst=1)   # 10 个令牌/秒
        stamps = []
        lock = threading.Lock()

        def worker():
            rl.acquire()
            with lock:
                stamps.append(time.monotonic())

        ts = [threading.Thread(target=worker) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertTrue(any(g > 0.01 for g in gaps),
                        f"并发放行间隔过小，说明令牌桶失效: {gaps}")


class TestQuotaFastFail(unittest.TestCase):
    """C: 错误识别正确"""

    def _raise_http(self, code, body):
        import urllib.error

        def fake_urlopen(req, timeout=None, context=None):
            raise urllib.error.HTTPError(
                "http://x", code, "Too Many Requests", {},
                __import__("io").BytesIO(body.encode()))
        return fake_urlopen

    def test_insufficient_balance_raises_terminal_error(self):
        """429 + 'insufficient balance' → 抛终态错误，不做退避重试"""
        import ai_explain
        ai_explain.urllib.request.urlopen = self._raise_http(
            429, '{"error":{"message":"insufficient balance"}}')
        orig = ai_explain._RATE_LIMITER
        rl = RateLimiter(qpm=1000)
        ai_explain._RATE_LIMITER = rl
        try:
            with self.assertRaises(RuntimeError) as ctx:
                ai_explain.call_llm([{"role": "user", "content": "x"}],
                                    MODELSCOPE, retries=2)
            self.assertIn("余额耗尽", str(ctx.exception))
            self.assertTrue(rl.is_exhausted)
        finally:
            ai_explain._RATE_LIMITER = orig

    def test_agnes_rate_limit_is_retryable(self):
        """429 + 'rate limit for free users'（Agnes）→ 不判终态，可退避重试"""
        import ai_explain
        ai_explain.urllib.request.urlopen = self._raise_http(
            429, '{"error":{"message":"rate limit for free users"}}')
        orig = ai_explain._RATE_LIMITER
        rl = RateLimiter(qpm=1000)
        ai_explain._RATE_LIMITER = rl
        try:
            with self.assertRaises(Exception) as ctx:
                # retries=0 → 只调一次就抛，验证没被判终态
                ai_explain.call_llm([{"role": "user", "content": "x"}],
                                    AGNES, retries=0)
            self.assertNotIsInstance(ctx.exception, RuntimeError)
            self.assertFalse(rl.is_exhausted, "Agnes 限流不应被判为余额耗尽")
        finally:
            ai_explain._RATE_LIMITER = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)

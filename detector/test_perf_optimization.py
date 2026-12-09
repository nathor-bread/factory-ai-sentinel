"""AI 解读性能优化回归测试。

固化三类不变量：
  A. thinking 三档控制的请求体构造正确
  B. 限速器行为正确（令牌桶间隔、429 全局冷却、余额耗尽终态）
  C. 余额耗尽时快速失败，不再空转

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


class TestThinkingPayload(unittest.TestCase):
    """A: thinking 三档控制 → 请求体字段正确"""

    def test_enable_thinking_false_sends_field(self):
        """关思考 → 必须下发 enable_thinking=false（这是 7 倍提速的关键）"""
        import ai_explain
        captured = {}

        def fake_urlopen(req, timeout=None, context=None):
            import json as _json
            captured.update(_json.loads(req.data.decode()))
            raise RuntimeError("stop_after_capture")

        ai_explain.urllib.request.urlopen = fake_urlopen
        try:
            ai_explain.call_llm([{"role": "user", "content": "x"}],
                                {"id": "m", "url": "http://x/v1", "apiKey": "k"},
                                enable_thinking=False)
        except RuntimeError:
            pass
        self.assertIn("enable_thinking", captured)
        self.assertFalse(captured["enable_thinking"])

    def test_thinking_budget_sends_field(self):
        """折中档 → 下发 thinking_budget，且不同时下发 enable_thinking"""
        import ai_explain
        captured = {}

        def fake_urlopen(req, timeout=None, context=None):
            import json as _json
            captured.update(_json.loads(req.data.decode()))
            raise RuntimeError("stop_after_capture")

        ai_explain.urllib.request.urlopen = fake_urlopen
        try:
            ai_explain.call_llm([{"role": "user", "content": "x"}],
                                {"id": "m", "url": "http://x/v1", "apiKey": "k"},
                                thinking_budget=512)
        except RuntimeError:
            pass
        self.assertEqual(captured.get("thinking_budget"), 512)
        self.assertNotIn("enable_thinking", captured)

    def test_default_omits_thinking_fields(self):
        """默认档 → 两个字段都不下发，沿用端点默认行为（向后兼容）"""
        import ai_explain
        captured = {}

        def fake_urlopen(req, timeout=None, context=None):
            import json as _json
            captured.update(_json.loads(req.data.decode()))
            raise RuntimeError("stop_after_capture")

        ai_explain.urllib.request.urlopen = fake_urlopen
        try:
            ai_explain.call_llm([{"role": "user", "content": "x"}],
                                {"id": "m", "url": "http://x/v1", "apiKey": "k"})
        except RuntimeError:
            pass
        self.assertNotIn("enable_thinking", captured)
        self.assertNotIn("thinking_budget", captured)


class TestRateLimiter(unittest.TestCase):
    """B: 限速器行为"""

    def test_token_bucket_enforces_interval(self):
        """QPM=12 → 最小间隔 5 秒"""
        rl = RateLimiter(qpm=12)
        self.assertAlmostEqual(rl.stats()["min_interval"], 5.0, places=3)

    def test_qpm_zero_disables_rate_limit(self):
        rl = RateLimiter(qpm=0)
        self.assertEqual(rl.stats()["min_interval"], 0.0)
        t0 = time.monotonic()
        for _ in range(5):
            rl.acquire()
        self.assertLess(time.monotonic() - t0, 1.0)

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
        rl = RateLimiter(qpm=600)   # 0.1 秒间隔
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
        # 并发下不可能严格 0.1 秒，但必须显著大于 0
        self.assertTrue(any(g > 0.01 for g in gaps),
                        f"并发放行间隔过小，说明令牌桶失效: {gaps}")


class TestQuotaFastFail(unittest.TestCase):
    """C: 余额耗尽 → 快速失败，不空转"""

    def test_insufficient_balance_raises_terminal_error(self):
        """429 + 'insufficient balance' → 抛终态错误，不做退避重试"""
        import ai_explain
        import urllib.error

        def fake_urlopen(req, timeout=None, context=None):
            raise urllib.error.HTTPError(
                "http://x", 429, "Too Many Requests",
                {}, __import__("io").BytesIO(b'{"error":{"message":"insufficient balance"}}'))

        ai_explain.urllib.request.urlopen = fake_urlopen
        # 用独立限速器避免污染全局单例状态
        orig = ai_explain._RATE_LIMITER
        rl = RateLimiter(qpm=1000)
        ai_explain._RATE_LIMITER = rl
        try:
            with self.assertRaises(RuntimeError) as ctx:
                ai_explain.call_llm([{"role": "user", "content": "x"}],
                                    {"id": "m", "url": "http://x/v1", "apiKey": "k"},
                                    retries=2)
            self.assertIn("余额耗尽", str(ctx.exception))
            self.assertTrue(rl.is_exhausted)
        finally:
            ai_explain._RATE_LIMITER = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)

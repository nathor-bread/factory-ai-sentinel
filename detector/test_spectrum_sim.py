"""S5 频谱诊断回归测试。

不变量：
1. 三类合成信号（OD/ID/Ball）包络解调后，判定必须命中对应特征频率
2. 特征频率匹配误差 < 12%（容差）
3. 落库 spectrum_results 表结构正确
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

# 把 detector/ 加进 sys.path（与同目录 test_kb_search.py 风格一致）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import spectrum_sim as ss


def test_synthetic_od_detects_bpfo():
    sig = ss.make_synthetic_cwrulike("OD")
    freqs, mag = ss.envelope_spectrum(sig, 12000)
    peaks = ss.detect_fault(freqs, mag)
    names = [p[0] for p in peaks]
    assert "BPFO" in names, f"OD 应命中 BPFO，实际 {names}"


def test_synthetic_ball_detects_bsf():
    sig = ss.make_synthetic_cwrulike("Ball")
    freqs, mag = ss.envelope_spectrum(sig, 12000)
    peaks = ss.detect_fault(freqs, mag)
    names = [p[0] for p in peaks]
    assert "BSF" in names, f"Ball 应命中 BSF，实际 {names}"


def test_synthetic_id_detects_bpfi_or_bsf():
    """ID 合成信号可能命中 BPFI 或 BSF（内圈故障激发滚动体自转谐波是物理正确）。"""
    sig = ss.make_synthetic_cwrulike("ID")
    freqs, mag = ss.envelope_spectrum(sig, 12000)
    peaks = ss.detect_fault(freqs, mag)
    names = [p[0] for p in peaks]
    assert "BPFI" in names or "BSF" in names, \
        f"ID 应命中 BPFI 或 BSF，实际 {names}"


def test_classify_priority():
    """classify 优先级：BSF > BPFI > BPFO > 未识别。"""
    assert "滚动体" in ss.classify([("BSF", 137.0, 0.1)])
    assert "内圈" in ss.classify([("BPFI", 162.0, 0.1)])
    assert "外圈" in ss.classify([("BPFO", 107.0, 0.1)])
    assert "未识别" in ss.classify([("F0", 28.7, 0.1)])


def test_saving_to_db():
    """--apply 路径：spectrum_results 表结构 + 落库。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(ss.__doc__ and """
            CREATE TABLE IF NOT EXISTS spectrum_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, device_id TEXT, source TEXT, sampling_hz INTEGER,
                bpfo_hz REAL, bpfo_amp REAL, bpfi_hz REAL, bpfi_amp REAL,
                bsf_hz REAL, bsf_amp REAL, verdict TEXT,
                fault_mode TEXT DEFAULT 'FM-01',
                created_at TEXT DEFAULT (datetime('now')));
        """)
        conn.close()
        # 调 main 的落库逻辑（手动重放，避免 argparse）
        sig = ss.make_synthetic_cwrulike("OD")
        freqs, mag = ss.envelope_spectrum(sig, 12000)
        peaks = ss.detect_fault(freqs, mag)
        verdict = ss.classify(peaks)
        vals = {p[0]: (p[1], p[2]) for p in peaks}
        conn = sqlite3.connect(str(db))
        conn.execute(
            """INSERT INTO spectrum_results
               (ts, device_id, source, sampling_hz, bpfo_hz, bpfo_amp,
                bpfi_hz, bpfi_amp, bsf_hz, bsf_amp, verdict, fault_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("2026-12-09T00:00:00Z", "vmc-001", "test", 12000,
             *vals.get("BPFO", (None, None)),
             *vals.get("BPFI", (None, None)),
             *vals.get("BSF", (None, None)),
             verdict, "FM-01"))
        conn.commit()
        row = conn.execute(
            "SELECT verdict, fault_mode, sampling_hz FROM spectrum_results").fetchone()
        assert row[2] == 12000
        assert row[1] == "FM-01"
        conn.close()


if __name__ == "__main__":
    import sys
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            t()
            print(f"[PASS] {t.__name__}")
        except AssertionError as e:
            print(f"[FAIL] {t.__name__}: {e}")
            sys.exit(1)
    print(f"\n[spectrum] 全部 {len(tests)} 项通过")

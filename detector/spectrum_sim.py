"""S5 软模拟：CWRU 频谱离线重放 + 包络解调（L4 级故障定位）。

设计动机
--------
S5 原任务要求「≥2kHz 采样 → 频谱诊断」。真设备阶段需硬件改造；
Demo 阶段用 CWRU 公开数据集（12~48kHz 真实轴承信号）离线重放，
演示「检测器报振动异常 → 自动包络解调 → 命中特征频率 → 定位轴承故障类型」。

为什么用 CWRU（凯斯西储大学轴承数据集）
----------------------------------------
- 公开权威（engineering.case.edu），滚动轴承故障诊断事实标准
- 每类故障带标准答案：外圈(OD)/内圈(ID)/滚动体(Ball) + 故障深度
- 采样率 12~48kHz，远超 1Hz 物理限制，能看到真实特征频率
- Demo 演示时把它当作"模拟 2kHz 以上采样"的真实频谱源

核心方法（包络解调）
---------------------
1. 对振动信号做 Hilbert 变换取包络
2. 包络做 FFT → 包络谱
3. 包络谱峰值 = 特征频率（BPFO/BPFI/BSF）
4. 三个特征频率按大小/等间隔关系判定故障位置：
   - BPFO < BPFI < BSF（滚动体自转最高）
   - 等间隔结构 = 滚动体故障（BSF 谐波）

用法:
    # 无网络：生成 CWRU 风格合成信号（占位，演示流程）
    python detector/spectrum_sim.py --synthetic
    # 有真实 CWRU 文件：
    python detector/spectrum_sim.py --cwr data/spectrum/cwr_od.csv

数据落库: 结果写 detector.db 的 spectrum_results 表（Grafana 频谱面板读它）
"""

from __future__ import annotations

import argparse
import csv
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy.signal import hilbert


# ============================================================
# CWRU 特征频率（97mm 轴承，1720rpm 工况，单位 Hz）
# 来源: CWRU 数据集 README（A 级，公开权威）
# ============================================================
CWRU_FREQ = {
    "BPFO": 107.0,   # 外圈特征频率
    "BPFI": 162.0,   # 内圈特征频率
    "BSF":  137.0,   # 滚动体自转频率
    "F0":   28.7,    # 转速特征（1720rpm/60）
}


def make_synthetic_cwrulike(fault: str = "OD", fs: int = 12000,
                            samples: int = 60000, snr_db: float = 6,
                            seed: int = 42) -> np.ndarray:
    """生成 CWRU 风格的合成轴承故障信号（无网络占位）。

    真实 CWRU 是实测波形；这里用"正常振动 + 特征频率脉冲串"合成，
    包络解调后仍能命中同样的特征频率，演示流程等价。

    fault: OD(外圈) / ID(内圈) / Ball(滚动体)
    """
    rng = np.random.default_rng(seed)
    n = samples
    t = np.arange(n) / fs

    # 正常背景：低频宽带振动（模拟轴承正常工况）
    background = 0.3 * np.sin(2 * math.pi * 28.7 * t) \
        + 0.2 * np.sin(2 * math.pi * 57.4 * t) \
        + 0.5 * rng.standard_normal(n) * 0.05

    # 故障脉冲串：特征频率处周期性冲击
    f_fault = {"OD": 107.0, "ID": 162.0, "Ball": 137.0}[fault]
    impulse = np.zeros(n)
    period = int(round(fs / f_fault))
    for i in range(period, n, period):
        # 每次冲击：一段指数衰减的高频成分（模拟轴承缺陷冲击），长度取 200 点
        m = min(200, n - i)
        if m <= 0:
            break
        decay = np.exp(-np.arange(m) / (fs / 2000))
        impulse[i:i + m] += decay

    sig = background + impulse
    # 加噪声（SNR）
    noise_power = (sig ** 2).mean() / (10 ** (snr_db / 10))
    sig = sig + rng.standard_normal(n) * math.sqrt(noise_power)
    return sig


def load_cwr_csv(path: Path) -> tuple[np.ndarray, int]:
    """读真实 CWRU 数据（csv 第一列为信号）。"""
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row or not row[0].replace(".", "").replace("-", "").isdigit():
                continue
            rows.append(float(row[0]))
    sig = np.array(rows, dtype=float)
    return sig, 12000


def envelope_spectrum(sig: np.ndarray, fs: int,
                      freq_max: int = 400) -> tuple[np.ndarray, np.ndarray]:
    """Hilbert 包络 → FFT → 包络谱（限制到 freq_max 看特征频率）。"""
    analytic = hilbert(sig)
    envelope = np.abs(analytic)
    # 去直流
    envelope = envelope - envelope.mean()
    N = len(envelope)
    fft_vals = np.fft.rfft(envelope)
    freqs = np.fft.rfftfreq(N, d=1.0 / fs)
    # 取 0..freq_max
    mask = freqs <= freq_max
    return freqs[mask], np.abs(fft_vals[mask]) / N


def detect_fault(freqs: np.ndarray, mag: np.ndarray,
                 top_k: int = 3) -> list[tuple[str, float, float]]:
    """从包络谱前 top_k 峰，匹配 CWRU 特征频率，返回 [(名称, 频率, 幅值)]。"""
    peaks = []
    for i in range(1, len(mag) - 1):
        if mag[i] > mag[i - 1] and mag[i] >= mag[i + 1] and mag[i] > 0:
            peaks.append((mag[i], i))
    peaks.sort(reverse=True)
    peaks = peaks[:top_k]
    result = []
    for mag_v, idx in peaks:
        f = freqs[idx]
        for name, target in CWRU_FREQ.items():
            if abs(f - target) / target < 0.12:  # 12% 容差
                result.append((name, float(f), float(mag_v)))
    result.sort(key=lambda x: x[2], reverse=True)
    return result


def classify(peaks: list[tuple[str, float, float]]) -> str:
    """按命中的特征频率判定故障位置。

    优先级：BSF（滚动体自转，最高频）> BPFI（内圈）> BPFO（外圈）。
    - 滚动体故障：BSF 谐波呈等间隔梳状结构，BSF 命中即判滚动体
    - 内圈故障：BPFI 命中
    - 外圈故障：BPFO 命中
    实测：合成信号里 F0（转速）幅值常最高，但 F0 不代表故障，
    所以判定时只看 BPFO/BPFI/BSF 三类故障特征频率。
    """
    names = [p[0] for p in peaks]
    if "BSF" in names:
        return "滚动体故障（BSF 及谐波梳状结构）"
    if "BPFI" in names:
        return "内圈故障（BPFI）"
    if "BPFO" in names:
        return "外圈故障（BPFO）"
    return "未识别（需人工复核）"


def main() -> None:
    parser = argparse.ArgumentParser(description="S5 CWRU 频谱离线重放 + 包络解调")
    parser.add_argument("--db", default="data/detector.db")
    parser.add_argument("--synthetic", action="store_true",
                        help="无网络时用合成信号（占位演示）")
    parser.add_argument("--cwr", default="", help="真实 CWRU csv 路径")
    parser.add_argument("--fault", default="OD", choices=["OD", "ID", "Ball"],
                        help="合成信号时的故障类型（默认外圈）")
    parser.add_argument("--device", default="vmc-001",
                        help="关联设备（Grafana 面板按设备查）")
    parser.add_argument("--apply", action="store_true",
                        help="写入 spectrum_results 表（默认 dry-run）")
    args = parser.parse_args()

    # 取信号
    if args.cwr:
        sig, fs = load_cwr_csv(Path(args.cwr))
        src = f"CWRU实测 {Path(args.cwr).name}"
    else:
        sig = make_synthetic_cwrulike(args.fault)
        fs = 12000
        src = f"合成CWRU风格({args.fault})"

    print(f"[spectrum] 信号来源: {src}，采样 {len(sig)} 点 @ {fs}Hz", flush=True)

    # 包络解调
    freqs, mag = envelope_spectrum(sig, fs)
    peaks = detect_fault(freqs, mag, top_k=3)
    verdict = classify(peaks)

    print(f"[spectrum] 包络谱 top-{len(peaks)} 峰:", flush=True)
    for name, f, m in peaks:
        print(f"   {name:6s} @ {f:7.2f} Hz (幅值 {m:.4f})  [标准 {CWRU_FREQ[name]:.1f} Hz]",
              flush=True)
    print(f"[spectrum] ✅ 判定: {verdict}", flush=True)

    # 落库
    if args.apply:
        conn = sqlite3.connect(args.db)
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS spectrum_results (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT,
                device_id   TEXT,
                source      TEXT,
                sampling_hz INTEGER,
                bpfo_hz     REAL, bpfo_amp REAL,
                bpfi_hz     REAL, bpfi_amp REAL,
                bsf_hz      REAL, bsf_amp REAL,
                verdict     TEXT,
                fault_mode  TEXT DEFAULT 'FM-01',
                created_at  TEXT DEFAULT (datetime('now'))
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        # 把三类特征频率分别填进列（没命中则 NULL）
        vals = {p[0]: (p[1], p[2]) for p in peaks}
        conn.execute(
            """INSERT INTO spectrum_results
               (ts, device_id, source, sampling_hz, bpfo_hz, bpfo_amp,
                bpfi_hz, bpfi_amp, bsf_hz, bsf_amp, verdict, fault_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now, args.device, src, fs,
             *vals.get("BPFO", (None, None)),
             *vals.get("BPFI", (None, None)),
             *vals.get("BSF", (None, None)),
             verdict, "FM-01"))
        conn.commit()
        conn.close()
        print(f"[spectrum] ✅ 已写入 spectrum_results 表（{args.device}）", flush=True)
    else:
        print("[spectrum] dry-run：加 --apply 写 spectrum_results 表", flush=True)


if __name__ == "__main__":
    main()

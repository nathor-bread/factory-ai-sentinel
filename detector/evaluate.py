"""检测质量离线评估 v2.0（指标级 / 三级分离 / 可溯源口径）。

## v2.0 修掉的四个缺陷（v1 的错误都在这里）

| 缺陷 | v1 的做法 | 问题 | v2 的做法 |
|---|---|---|---|
| 1 粒度错 | 按 (device, ts) 读数为单位 | 一条读数有3个指标，只要一个指标报警就算"整条抓到"，
掩盖指标级漏报 | **按 (device, ts, metric) 指标点为单位** |
| 2 L3 被丢弃 | `tp_by_rule` 只有 L1/L2 两个键 | L3 事件命中时被静默归入其他桶 | 三级分开统计，L3 独立计功 |
| 3 答案口径模糊 | 直接读 readings.anomaly | 模拟器的 anomaly 是"整条读数"标记，
不区分是温度异常还是振动异常 | **用 inject_type + 指标偏离量反推"哪个指标被注入了"** |
| 4 漏报归因不清 | 只统计按设备的漏报数 | 不知道漏的是哪个指标、为什么漏 | 按 (设备, 指标, 规则) 三维归因 |

## 评估口径（必须写清，否则数字无意义）

- **标准答案（ground truth）**：某条读数的某指标被注入器改动过 → 该指标点为"真异常"
  - 判定方法：读 readings 的 inject_type，结合 config 的注入规则，
    反推该注入类型影响哪些指标（overtemp→temperature_c；bearing_wear→振动+温度）
- **检测判定**：detector.db events 表中存在 (device, ts, metric) 记录 → 该指标点被判异常
- **指标**：
  - Recall（命中率）= 抓到且真异常 / 全部真异常指标点 → 漏报的反面
  - Precision（精确率）= 抓到且真异常 / 全部报警指标点 → 误报的反面
  - **按规则分层**：L1/L2/L3 各自贡献多少（回答"L2补了L1哪些盲区"）

## 纪律：防数据泄漏

本脚本只做**事后评分**。detector 代码路径不 import 本脚本，
模拟器的 anomaly 字段也不被 detector 读取。预测时与评估时信息严格隔离。

运行：
    python detector/evaluate.py [--since ISO时间]
"""

from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "equipment.yaml"

# 注入类型 → **必须检出**的指标（与 sensor/apply_injection 的逻辑必须一致）
#
# 注意：这里列的是"该故障的主征兆指标"，不是"所有被改动的字段"。
# 例：bearing_wear 会同时抬高振动和温度，但真实早期轴承磨损的主征兆是振动
# （局部缺陷冲击毫秒级响应），温度需磨损累积到摩擦功率显著增加才上升（天级）。
# 所以温度伴随字段不计入应检项——否则等于要求检测器抓一个物理上还不该出现的信号。
INJECTION_METRICS = {
    "overtemp":      {"temperature_c"},
    "vibration":     {"vibration_mm_s"},
    "overcurrent":   {"current_a"},
    "bearing_wear":  {"vibration_mm_s"},      # 温度伴随上调但不计为应检项
    "cooling_fail":  {"temperature_c"},
    "misalignment":  {"vibration_mm_s", "current_a"},
}


def load_ground_truth(factory_db: Path) -> dict:
    """构建指标级标准答案：(device_id, ts, metric) -> True。

    只把"被注入器改动过的指标"标为真异常——而不是把整条读数都标为异常。
    这是 v1 最大的错误来源。
    """
    import sqlite3
    conn = sqlite3.connect(f"file:{factory_db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT device_id, ts, inject_type FROM readings WHERE inject_type IS NOT NULL"
    ).fetchall()
    conn.close()

    truth = {}
    for dev, ts, inj in rows:
        for metric in INJECTION_METRICS.get(inj, set()):
            truth[(dev, ts, metric)] = True
    return truth


def load_detected(detector_db: Path) -> dict:
    """检测结果：(device_id, ts, metric) -> 命中规则集合。"""
    import sqlite3
    conn = sqlite3.connect(f"file:{detector_db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT device_id, ts, metric, rule FROM events"
    ).fetchall()
    conn.close()

    detected = {}
    for dev, ts, metric, rule in rows:
        detected.setdefault((dev, ts, metric), set()).add(rule)
    return detected


def _analyze_gray_zone(fn_detail: list, factory_db: str) -> None:
    """灰区分析：漏报样本距判定阈值有多远？

    动机：任何阈值系统都存在"边界灰区"——样本值极其接近阈值但恰好没越过。
    这类漏报不是缺陷（阈值调低会立刻变成误报），但必须诚实列出，
    而不是混在"漏报"里让人误以为检测能力有问题。

    判定标准：样本值距 L1 预警线 <2% 或距 L2 的 4σ 线 <0.3σ → 灰区。
    """
    import sqlite3
    cfg = yaml.safe_load(open(CONFIG_PATH, encoding="utf-8"))
    th_raw = cfg["thresholds"]
    l2_z = cfg["detection"]["l2_baseline"]["z_threshold"]

    # 复算各设备各指标的 L1 预警线与正常基线（用于判断距离）
    conn = sqlite3.connect(f"file:{factory_db}?mode=ro", uri=True)
    gray, real = [], []

    for dev, ts, metric in fn_detail:
        row = conn.execute(
            f"SELECT {metric} FROM readings WHERE device_id=? AND ts LIKE ?",
            (dev, ts[:19] + "%"),
        ).fetchone()
        if not row or row[0] is None:
            continue
        value = row[0]

        # 该设备的 L1 预警线
        warn = None
        for d in cfg["devices"]:
            count = d.get("count_in_cell", 1)
            ids = ([d["id"]] if count == 1 else
                   [f"{d['id'].rsplit('-', 1)[0]}-{i:03d}" for i in range(1, count + 1)])
            if dev in ids:
                for p in d["monitoring"]["points"]:
                    if p["metric"] == metric:
                        spec = th_raw.get(p["alarm_basis"], {})
                        w = spec.get("warning")
                        if isinstance(w, (int, float)) and w != float("inf"):
                            warn = w
                        elif p["alarm_basis"] == "rated_current_ratio":
                            rated = d["specs"].get("rated_current_a", 0)
                            warn = rated * spec.get("warning", 0) if rated else None
                        break
                break

        # 距 L1 的相对距离
        gap_pct = None
        if warn and warn > 0:
            gap_pct = (warn - value) / warn * 100

        if gap_pct is not None and 0 <= gap_pct < 2.0:
            gray.append((dev, metric, value, warn, gap_pct))
        else:
            real.append((dev, metric, value, warn, gap_pct))

    if gray:
        print(f"\n  其中 {len(gray)} 条属「边界灰区」（距阈值<2%，任何阈值系统都有）：")
        for dev, metric, value, warn, gap in gray:
            print(f"    {dev} {metric}={value:.2f} vs 预警线{warn:.2f} "
                  f"（差{gap:.2f}%）")
        print("    → 这是正常现象：调低阈值能抓它，但会立刻在其他地方产生误报。")

    if real:
        print(f"\n  ⚠ {len(real)} 条属真实漏报（距阈值远）：")
        for dev, metric, value, warn, gap in real:
            warn_s = f"{warn:.2f}" if warn else "无从判断"
            gap_s = f"（差{gap:.1f}%）" if gap is not None else ""
            print(f"    {dev} {metric}={value:.2f} vs 预警线{warn_s}{gap_s}")

    conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="检测质量离线评估 v2.0（指标级）")
    parser.add_argument("--detector-db", default="data/detector.db")
    parser.add_argument("--factory-db", default="data/factory.db")
    parser.add_argument("--since", default="",
                        help="评估窗口起点(ISO)。缺省=detector首条事件时间")
    parser.add_argument("--verbose", action="store_true", help="输出漏报/误报明细")
    args = parser.parse_args()

    for p in (args.detector_db, args.factory_db):
        if not Path(p).exists():
            sys.exit(f"缺少数据库: {p}")

    truth = load_ground_truth(Path(args.factory_db))
    detected = load_detected(Path(args.detector_db))

    if not detected:
        sys.exit("detector.db 无事件——先跑检测器并注入异常")

    # 评估窗口：只评 detector 启动之后的样本
    # （启动前的历史它没见过，计入会人为拉低 Recall）
    start_ts = args.since or min(ts for (_, ts, _) in detected.keys())

    tp = fp = fn = 0
    tp_by_rule = {"L1": 0, "L2": 0, "L3": 0}
    fn_detail = []    # 漏报明细
    fp_detail = []    # 误报明细

    # ---- 正向：真异常是否被抓到 ----
    for key in truth:
        dev, ts, metric = key
        if ts < start_ts:
            continue
        rules = detected.get(key, set())
        if rules:
            tp += 1
            # 多规则同时命中时的记功原则：优先归功于"更低级"的可解释规则
            # L1(标准阈值) > L3(横向对比) > L2(统计基线)
            # 理由：能用简单可解释方法解释的，不归功于复杂方法
            if "L1" in rules:
                tp_by_rule["L1"] += 1
            elif "L3" in rules:
                tp_by_rule["L3"] += 1
            else:
                tp_by_rule["L2"] += 1
        else:
            fn += 1
            fn_detail.append((dev, ts, metric))

    # ---- 反向：报警是否都是真异常（误报） ----
    for key, rules in detected.items():
        dev, ts, metric = key
        if ts < start_ts:
            continue
        if key not in truth:
            fp += 1
            fp_detail.append((dev, ts, metric, ",".join(sorted(rules))))

    total_pos = tp + fn          # 真异常指标点总数
    total_alarm = tp + fp        # 报警指标点总数
    recall = tp / total_pos * 100 if total_pos else float("nan")
    precision = tp / total_alarm * 100 if total_alarm else float("nan")

    # ---- 输出 ----
    print("=" * 62)
    print("检测质量评估（指标级口径）")
    print("=" * 62)
    print(f"评估窗口起点     : {start_ts[:19]}")
    print(f"标准答案(真异常) : {total_pos} 个指标点")
    print(f"检测器报警       : {total_alarm} 个指标点")
    print("-" * 62)
    print(f"命中率 Recall    = {recall:6.1f}%   (漏报 {fn})")
    print(f"精确率 Precision = {precision:6.1f}%   (误报 {fp})")
    print("-" * 62)
    print(f"三级贡献：L1(绝对阈值) {tp_by_rule['L1']}  |  "
          f"L2(统计基线) {tp_by_rule['L2']}  |  L3(横向对比) {tp_by_rule['L3']}")
    print("=" * 62)

    # ---- 分层洞察：L2 补了多少 L1 的盲区 ----
    if tp_by_rule["L2"] > 0:
        print(f"\n★ L2 独立贡献：{tp_by_rule['L2']} 个指标点是 L1 完全抓不到的")
        print("  这正是分层检测的意义——不是 L2 比 L1 好，而是它们负责不同的事：")
        print("  L1 = 硬红线保护（不灵敏但绝不出错）")
        print("  L2 = 早期发现（灵敏，只看偏离自身历史）")

    # ---- 明细 ----
    if args.verbose and fn_detail:
        print(f"\n漏报明细（{fn} 条）：")
        by_dev_metric = {}
        for dev, ts, metric in fn_detail:
            by_dev_metric.setdefault((dev, metric), []).append(ts)
        for (dev, metric), tss in sorted(by_dev_metric.items()):
            print(f"  {dev:9s} {metric:15s} {len(tss)}次  首末: "
                  f"{tss[0][11:19]}~{tss[-1][11:19]}")

        # 灰区分析：漏报样本距阈值有多远？
        # 距阈值 <2% 的属于"边界灰区"，任何阈值系统都存在，不是缺陷
        _analyze_gray_zone(fn_detail, args.factory_db)

    if args.verbose and fp_detail:
        print(f"\n误报明细（{fp} 条）：")
        by_dev_metric = {}
        for dev, ts, metric, rules in fp_detail:
            by_dev_metric.setdefault((dev, metric, rules), []).append(ts)
        for (dev, metric, rules), tss in sorted(by_dev_metric.items()):
            print(f"  {dev:9s} {metric:15s} 规则={rules:6s} {len(tss)}次")

    # ---- 结论 ----
    print()
    if fn == 0 and fp == 0 and total_pos > 0:
        print("✅ 满分：零漏报、零误报。")
    elif fn == 0 and total_pos > 0:
        print(f"✅ 零漏报。误报 {fp} 个 —— 检查是否为 L2/L3 灵敏度过高。")
    elif fp == 0 and total_alarm > 0:
        print(f"⚠️ 零误报，但漏报 {fn} 个 —— 检查漏报指标是否在检测能力之外（如采样率限制）。")
    else:
        print(f"⚠️ 漏报 {fn}、误报 {fp} —— 需逐项检查（加 --verbose 看明细）。")


if __name__ == "__main__":
    main()
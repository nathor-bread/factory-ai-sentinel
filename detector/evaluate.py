"""离线评估：检测质量 = 用"标准答案"给检测器对分。

对照关系：
- 标准答案   : data/factory.db  readings.anomaly   （模拟器自首，不参与判定仅用于评分）
- 检测器判定 : data/detector.db events（有事件=判定异常）
- 关联键     : (device_id, ts)

指标口径（必须写清，否则数字无意义）：
- 命中率 Recall    = 抓到且自首 / 全部自首     —— 漏报的反面，越高越好
- 精确率 Precision = 抓到且自首 / 全部报警     —— 误报的反面，越高越好
- 按规则分层统计 L1/L2 各自贡献，回答"L2是否补上了L1的盲区"

前提纪律（见 ml-modeling-playbook 防泄漏）：detector 代码路径不 import 本脚本，
本脚本只做事后评分——预测时与评估时信息严格隔离。

运行：python detector/evaluate.py [--detector-db data/detector.db] [--factory-db data/factory.db]
"""

import argparse
import sqlite3
import sys
from pathlib import Path


def load_label_map(factory_db: Path) -> dict:
    """自首答案表: (device_id, ts) -> anomaly(0/1)。只取detector启动后的区间由调用方对齐。"""
    conn = sqlite3.connect(factory_db)
    rows = conn.execute("SELECT device_id, ts, anomaly FROM readings").fetchall()
    conn.close()
    return {(d, t): a for d, t, a in rows}


def load_detected(detector_db: Path) -> dict:
    """检测表: (device_id, ts) -> 命中规则集合。同一读数可能L1/L2都命中。"""
    conn = sqlite3.connect(detector_db)
    rows = conn.execute("SELECT device_id, ts, rule FROM events").fetchall()
    conn.close()
    detected = {}
    for d, t, r in rows:
        detected.setdefault((d, t), set()).add(r)
    return detected


def main() -> None:
    parser = argparse.ArgumentParser(description="检测质量离线评估")
    parser.add_argument("--detector-db", default="data/detector.db")
    parser.add_argument("--factory-db", default="data/factory.db")
    parser.add_argument("--since", default="",
                        help="评估窗口起点(ISO格式, 传detector启动时刻); 缺省用首条事件时间")
    args = parser.parse_args()

    for p in (args.detector_db, args.factory_db):
        if not Path(p).exists():
            sys.exit(f"缺少数据库: {p}（先跑detector并注入异常，再评估）")

    labels = load_label_map(Path(args.factory_db))
    detected = load_detected(Path(args.detector_db))

    # 时间对齐：只在detector启动后的窗口评分（启动前的历史数据它没见过，不计入）
    # 优先用显式传入的启动时刻；缺省以detector首条事件时间为下界（近似，
    # 会漏掉"启动后但首个事件前"的样本——M0阶段可接受，交付级应传--since）
    start_ts = args.since or min(t for (_, t) in detected.keys())

    tp = fp = fn = 0          # 抓到 / 误报 / 漏报
    tp_by_rule = {"L1": 0, "L2": 0}
    fn_devices = {}

    for key, label in labels.items():
        dev, ts = key
        if ts < start_ts:
            continue
        hit = key in detected
        if label == 1 and hit:
            tp += 1
            rules = detected[key]
            # L1/L2同时命中时归功L1（规则优先原则：可解释的简单方法优先记功）
            tp_by_rule["L1" if "L1" in rules else "L2"] += 1
        elif label == 1 and not hit:
            fn += 1
            fn_devices[dev] = fn_devices.get(dev, 0) + 1
        elif label == 0 and hit:
            fp += 1

    total_pos = tp + fn
    total_alarm = tp + fp
    recall = tp / total_pos * 100 if total_pos else float("nan")
    precision = tp / total_alarm * 100 if total_alarm else float("nan")

    print("=" * 52)
    print(f"评估窗口起点(对齐detector启动): {start_ts[:19]}")
    print(f"标准答案异常点 : {total_pos}")
    print(f"检测器报警点   : {total_alarm}  (L1记功 {tp_by_rule['L1']}, L2记功 {tp_by_rule['L2']})")
    print("-" * 52)
    print(f"命中率 Recall    = {recall:.1f}%   (漏报 {fn})")
    print(f"精确率 Precision = {precision:.1f}%   (误报 {fp})")
    if fn_devices:
        print(f"漏报分布: {fn_devices}")
    print("=" * 52)
    # 结论模板：给案例集直接引用的一句话
    if fn == 0 and fp == 0 and total_pos > 0:
        print("✅ 满分：L1+L2组合在本次实验数据上零漏报零误报。")
    elif fn == 0 and total_pos > 0:
        print(f"✅ 零漏报；误报{fp}个——检查是否为L2对正常波动过敏感(可上调Z_THRESHOLD)。")
    else:
        print("⚠️ 存在漏报——检查L1阈值覆盖与L2冷启动区间。")


if __name__ == "__main__":
    main()

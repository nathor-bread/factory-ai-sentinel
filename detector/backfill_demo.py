"""S4 软模拟：故障标准答案回填（经验沉淀闭环）。

设计动机
--------
S4 原任务要求「真实故障回填 events 表 + 月度阈值复核」。
真设备阶段才接真实故障；Demo 阶段用 config/fault_ground_truth.yaml
（标准答案表）把"已知真实故障"回填进 events.diagnosis/confirmed，
演示「故障 → 检测 → 人工确认 → 经验沉淀」闭环。

匹配规则（确定性、可重放）
--------------------------
1. 读 events 表里 confirmed=0 且 diagnosis IS NULL 的未确认事件
2. 按 (inject_type 对应 device+metric 组合) 匹配标准答案表
   - events 表没有 inject_type 字段，用 (device_id, metric, rule, level)
     匹配：每个注入类型在标准答案表里有唯一的 device+metric 组合
3. 命中 → 写 diagnosis / action / confirmed=1 / filled_by='demo' / filled_at
4. 未命中（误报场景）→ confirmed=-1（标注误报），filled_by='demo'

用法:
    python detector/backfill_demo.py [--db data/detector.db] [--dry-run]

安全:
- 默认 dry-run，只打印不写库；加 --apply 才真正回填
- 幂等：只填 confirmed=0 的，重复跑不覆盖已确认的
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import yaml

GT_PATH = Path(__file__).resolve().parent.parent / "config" / "fault_ground_truth.yaml"


def load_ground_truth() -> dict:
    """读标准答案表，建 (device_id, metric) -> 答案 的索引。"""
    cfg = yaml.safe_load(GT_PATH.read_text(encoding="utf-8"))
    index: dict[tuple[str, str], dict] = {}
    for item in cfg["ground_truth"]:
        key = (item["device"], item["metric"])
        # 同 (device,metric) 多条时按 id 升序覆盖（标准答案表里唯一）
        index[key] = item
    return index


def match_event(device: str, metric: str, index: dict) -> dict | None:
    """按 (device, metric) 匹配标准答案。"""
    return index.get((device, metric))


def main() -> None:
    parser = argparse.ArgumentParser(description="S4 故障标准答案回填（软模拟真实故障）")
    parser.add_argument("--db", default="data/detector.db")
    parser.add_argument("--apply", action="store_true",
                        help="真正写库（默认 dry-run 只打印）")
    args = parser.parse_args()

    index = load_ground_truth()
    print(f"[backfill] 标准答案表加载：{len(index)} 组 (device,metric) 组合", flush=True)

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA busy_timeout=5000;")

    # 未确认事件（confirmed=0 且 diagnosis 为空 = 还没人工确认的）
    rows = conn.execute(
        "SELECT id, device_id, metric, rule, level, value, ts FROM events "
        "WHERE confirmed=0 AND (diagnosis IS NULL OR diagnosis='') "
        "ORDER BY id").fetchall()
    print(f"[backfill] 待回填事件 {len(rows)} 条", flush=True)

    now = datetime.now(timezone.utc).isoformat()
    filled, mislabeled = 0, 0

    for ev in rows:
        eid, dev, metric, rule, level, value, ts = ev
        ans = match_event(dev, metric, index)
        if ans:
            # 命中标准答案 → 确认真实故障
            conn.execute(
                """UPDATE events SET diagnosis=?, action=?, confirmed=1,
                   filled_by='demo', filled_at=? WHERE id=?""",
                (ans["diagnosis"], ans["action"], now, eid))
            filled += 1
            if not args.apply:
                print(f"[backfill] (dry-run) #{eid} {dev} {metric} -> {ans['id']} "
                      f"{ans['diagnosis'][:30]}… [SOP/cause: {ans['cause'][:24]}]", flush=True)
        else:
            # 没匹配上 → 标注为"需人工复核"（可能是误报或表外故障）
            conn.execute(
                """UPDATE events SET diagnosis='（未匹配标准答案，需人工复核）',
                   confirmed=0, filled_by='demo', filled_at=? WHERE id=?""",
                (now, eid))
            mislabeled += 1
            if not args.apply:
                print(f"[backfill] (dry-run) #{eid} {dev} {metric} -> 未匹配，留人工复核",
                      flush=True)

    if args.apply:
        conn.commit()
        print(f"[backfill] ✅ 已回填 {filled} 条确认，{mislabeled} 条待人工复核", flush=True)
    else:
        print(f"[backfill] dry-run 完成：将回填 {filled} 确认 + {mislabeled} 人工复核。"
              f"加 --apply 写库", flush=True)

    conn.close()


if __name__ == "__main__":
    main()

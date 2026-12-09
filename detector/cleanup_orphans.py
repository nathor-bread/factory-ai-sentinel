"""清理 ai_interpretations 表中的孤儿记录。

### 为什么需要它
events 表在重新播种（factory.db 重建后重跑仿真）时，event_id 会整体位移。
旧 id 对应的解读会留在 ai_interpretations 里成为"孤儿"——event_id 在 events 表中
已不存在。Grafana 的「AI 解读」面板直接查这张表，会显示这些指向幽灵事件的脏数据。

本工具按 **ts + device_id + metric** 三元组把孤儿重新映射到新的 event_id：
  - 新 event_id 存在但**尚无解读** → 改写 event_id（保留解读内容，不浪费 LLM 调用）
  - 新 event_id 已有解读 → 删除孤儿（同一物理事件的重复解读，保留已有那份）
  - 无法映射 → 删除（该物理事件已不存在，解读没有意义）

### 用法
  python detector/cleanup_orphans.py --db data/detector.db            # 默认 dry-run
  python detector/cleanup_orphans.py --db data/detector.db --apply    # 真正执行

dry-run 是默认行为，符合"先看再动"的纪律。
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path


def find_orphans(conn: sqlite3.Connection) -> list[tuple]:
    """返回孤儿记录。

    每条为 (old_event_id, ts, device_id, metric, action, new_event_id)：
      action='remap'  → 目标新 id 存在且尚无解读，可安全改写
      action='drop'   → 目标新 id 已有解读（重复）或物理事件已不存在，应删除
    """
    rows = conn.execute("""
        SELECT ai.event_id, ai.ts, ai.device_id, ai.metric
        FROM ai_interpretations ai
        LEFT JOIN events e ON e.id = ai.event_id
        WHERE e.id IS NULL
        ORDER BY ai.event_id
    """).fetchall()

    orphans = []
    for old_id, ts, dev, metric in rows:
        cands = conn.execute(
            "SELECT id FROM events WHERE ts=? AND device_id=? AND metric=?",
            (ts, dev, metric),
        ).fetchall()
        if len(cands) != 1:
            # 物理事件已不存在（或不唯一），解读没有归属 → 删除
            orphans.append((old_id, ts, dev, metric, "drop", None))
            continue
        new_id = cands[0][0]
        has = conn.execute(
            "SELECT 1 FROM ai_interpretations WHERE event_id=?", (new_id,)
        ).fetchone()
        if has:
            # 新 id 已有解读 → 这是同一物理事件的重复解读，保留已有的那份
            orphans.append((old_id, ts, dev, metric, "drop", new_id))
        else:
            orphans.append((old_id, ts, dev, metric, "remap", new_id))
    return orphans


def main() -> None:
    ap = argparse.ArgumentParser(description="清理 AI 解读孤儿记录")
    ap.add_argument("--db", default="data/detector.db")
    ap.add_argument("--apply", action="store_true",
                    help="真正执行（默认只打印预览）")
    ap.add_argument("--backup", action="store_true",
                    help="执行前先备份数据库文件")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        sys.exit(f"数据库不存在：{db_path}")

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA busy_timeout=5000")

    orphans = find_orphans(conn)
    total = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
    remap = [o for o in orphans if o[4] == "remap"]
    drop = [o for o in orphans if o[4] == "drop"]

    print(f"解读总数: {total}")
    print(f"孤儿记录: {len(orphans)}"
          f"（可重映射 {len(remap)}，需删除 {len(drop)}）")
    for old_id, ts, dev, metric, action, new_id in orphans:
        if action == "remap":
            tag = f"→ 改写为 event_id={new_id}（新 id 尚无解读）"
        elif new_id:
            tag = f"→ 删除（新 id={new_id} 已有解读，重复）"
        else:
            tag = "→ 删除（物理事件已不存在）"
        print(f"  旧 id={old_id}  {dev}/{metric}  {ts}{tag}")

    if not orphans:
        print("\n无需清理 ✅")
        conn.close()
        return

    if not args.apply:
        print(f"\n这是 dry-run。加 --apply 执行（{len(remap)} 条改写 + "
              f"{len(drop)} 条删除）。")
        conn.close()
        return

    if args.backup:
        bak = db_path.with_suffix(db_path.suffix + ".bak-orphan-cleanup")
        shutil.copy2(db_path, bak)
        print(f"\n已备份：{bak}")

    for old_id, ts, dev, metric, action, new_id in remap:
        conn.execute(
            "UPDATE ai_interpretations SET event_id=? WHERE event_id=?",
            (new_id, old_id),
        )
    if drop:
        conn.executemany(
            "DELETE FROM ai_interpretations WHERE event_id=?",
            [(o[0],) for o in drop],
        )
    conn.commit()

    after = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
    still = len(find_orphans(conn))
    print(f"\n完成：解读数 {total} → {after}，剩余孤儿 {still}")
    conn.close()


if __name__ == "__main__":
    main()

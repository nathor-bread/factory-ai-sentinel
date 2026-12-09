"""批量补全 AI 解读：循环 _auto_explain_unread 直到所有 events 都有解读。

用法：
  python detector/backfill_ai.py --db data/detector.db --factory-db data/factory.db \
      --ai-model 1 --rounds 20 --batch 20

每轮补 batch=20 条，rounds 轮；全部补完或 LLM 报错即停。
"""
import argparse
import sys
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "detector"))

from detector import _auto_explain_unread  # noqa: E402
import detector as detector_mod  # noqa: E402
import sqlite3  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="批量补全 AI 解读")
    parser.add_argument("--db", default="data/detector.db")
    parser.add_argument("--factory-db", default="data/factory.db")
    parser.add_argument("--config", default=str(BASE_DIR / "config" / "equipment.yaml"))
    parser.add_argument("--ai-model", type=int, default=1,
                        help="models.json 索引（1=Qwen 绕开 agnes 502）")
    parser.add_argument("--rounds", type=int, default=20, help="最多跑几轮")
    parser.add_argument("--batch", type=int, default=20, help="每轮补几条")
    args = parser.parse_args()

    import json
    from pathlib import Path as _P
    models_json = _P.home() / ".workbuddy" / "models.json"
    models = json.load(open(models_json, encoding="utf-8"))
    if args.ai_model >= len(models):
        sys.exit(f"模型索引 {args.ai_model} 越界（共 {len(models)} 个）")
    model_cfg = models[args.ai_model]
    if not model_cfg["url"].rstrip("/").endswith("chat/completions"):
        model_cfg["url"] = model_cfg["url"].rstrip("/") + "/chat/completions"

    cfg = yaml.safe_load(open(args.config, encoding="utf-8"))
    db_path = Path(args.db)
    factory_db = Path(args.factory_db)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_interpretations (
        event_id INTEGER PRIMARY KEY, ts TEXT, device_id TEXT, metric TEXT,
        value REAL, rule TEXT, severity TEXT, cause TEXT, actions TEXT,
        confidence TEXT, sop TEXT, created_at TEXT DEFAULT (datetime('now'))
    )""")
    conn.commit()

    print(f"[backfill_ai] 模型 {model_cfg.get('id')}，db={db_path}，factory_db={factory_db}", flush=True)
    print(f"[backfill_ai] 初始未解读事件数: "
          f"{conn.execute('SELECT COUNT(*) FROM events WHERE id NOT IN (SELECT event_id FROM ai_interpretations)').fetchone()[0]}",
          flush=True)

    for r in range(args.rounds):
        n_before = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
        _auto_explain_unread(conn, str(db_path), cfg, model_cfg, factory_db,
                              batch=args.batch, limit=0)
        n_after = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
        progress = n_after - n_before
        print(f"[backfill_ai] 第{r+1}轮 补 {progress} 条（累计 {n_after}）", flush=True)
        if progress == 0:
            print(f"[backfill_ai] 本轮 0 条（LLM 报错或全补完），停止", flush=True)
            break

    total_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
    print(f"[backfill_ai] 完成：events={total_events}，ai_interpretations={done}，"
          f"补全率 {done}/{total_events} = {done*100//max(total_events,1)}%", flush=True)
    conn.close()


if __name__ == "__main__":
    main()

"""批量补全 AI 解读：循环 _auto_explain_unread 直到所有 events 都有解读。

用法：
  python detector/backfill_ai.py --db data/detector.db --factory-db data/factory.db \
      --ai-model 2 --rounds 20 --batch 20 --workers 4 --no-thinking

每轮补 batch=20 条，rounds 轮；全部补完或 LLM 报错即停。

### 性能（2026-12-09 实测）
单条解读 40～90 秒的主因是 Qwen3.8 的"深度思考"token（2700～6000 个/次），
不是本地计算（本地取数+拼 prompt 仅 0.09 秒）。
  --no-thinking + --workers 4：58s/条 → 约 2.5s/条（23 倍）
注意：ModelScope 免费额度对并发敏感，--workers 8 会触发 HTTP 429 限流，
建议不超过 4。
"""
import argparse
import sys
import time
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
    parser.add_argument("--ai-model", type=int, default=0,
                        help="models.json 索引（0=Agnes，免费额度约2QPM；1/2=Qwen 需充值）")
    parser.add_argument("--rounds", type=int, default=20, help="最多跑几轮")
    parser.add_argument("--batch", type=int, default=20, help="每轮补几条")
    parser.add_argument("--workers", type=int, default=2,
                        help="LLM 并发路数（默认2；并发再高也会被免费额度限流拒绝）")
    parser.add_argument("--no-thinking", action="store_true",
                        help="关闭模型深度思考：单条 56s → 8s，实测 JSON 质量无下降")
    parser.add_argument("--thinking-budget", type=int, default=None,
                        help="限制思考预算 token（折中档，如 512 → 约 13s/条）")
    parser.add_argument("--qpm", type=int, default=4,
                        help="限速：每分钟最多请求数（默认4；Agnes 免费额度实测约2QPM）")
    parser.add_argument("--burst", type=int, default=3,
                        help="令牌桶突发容量（默认3；Agnes 允许短时突发，实测连打5条可通过）")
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

    # 三档思考控制：--no-thinking 优先，其次 --thinking-budget，否则沿用端点默认
    if args.no_thinking:
        enable_thinking, thinking_budget = False, None
    elif args.thinking_budget is not None:
        enable_thinking, thinking_budget = None, args.thinking_budget
    else:
        enable_thinking, thinking_budget = None, None

    cfg = yaml.safe_load(open(args.config, encoding="utf-8"))
    db_path = Path(args.db)
    factory_db = Path(args.factory_db)

    # 设置全局限速（ModelScope 按 QPM 限流，与并发数无关）。
    # 必须改共享单例本身，不能改某个 ai_explain 模块实例——
    # detector._auto_explain_unread 会用 spec_from_file_location 重新加载 ai_explain。
    from rate_limit import RATE_LIMITER
    RATE_LIMITER.configure(args.qpm, args.burst)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_interpretations (
        event_id INTEGER PRIMARY KEY, ts TEXT, device_id TEXT, metric TEXT,
        value REAL, rule TEXT, severity TEXT, cause TEXT, actions TEXT,
        confidence TEXT, sop TEXT, created_at TEXT DEFAULT (datetime('now'))
    )""")
    conn.commit()

    print(f"[backfill_ai] 模型 {model_cfg.get('id')}，db={db_path}，factory_db={factory_db}", flush=True)
    print(f"[backfill_ai] 参数：并发={args.workers}，限速={args.qpm}QPM(突发{args.burst})，thinking="
          f"{'关闭' if enable_thinking is False else ('预算'+str(thinking_budget) if thinking_budget else '端点默认')}",
          flush=True)
    print(f"[backfill_ai] 初始未解读事件数: "
          f"{conn.execute('SELECT COUNT(*) FROM events WHERE id NOT IN (SELECT event_id FROM ai_interpretations)').fetchone()[0]}",
          flush=True)

    for r in range(args.rounds):
        n_before = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
        t0 = time.time()
        _auto_explain_unread(conn, str(db_path), cfg, model_cfg, factory_db,
                              batch=args.batch, limit=0,
                              workers=args.workers,
                              enable_thinking=enable_thinking,
                              thinking_budget=thinking_budget)
        n_after = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
        progress = n_after - n_before
        dt = time.time() - t0
        rate = progress / dt if dt > 0 and progress else 0
        print(f"[backfill_ai] 第{r+1}轮 补 {progress} 条（累计 {n_after}）"
              f"，耗时 {dt:.1f}s，{rate:.2f} 条/秒", flush=True)
        if progress == 0:
            print(f"[backfill_ai] 本轮 0 条（LLM 报错或全补完），停止", flush=True)
            break
        # 余额耗尽时立即停止，不再空转后续轮次
        if RATE_LIMITER.is_exhausted:
            print("[backfill_ai] ⚠ 检测到账户余额耗尽，已停止补全。"
                  "充值或更换 models.json 端点后重跑本命令即可续补"
                  "（已落库部分幂等保留，不会重复）。", flush=True)
            break

    total_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM ai_interpretations").fetchone()[0]
    print(f"[backfill_ai] 完成：events={total_events}，ai_interpretations={done}，"
          f"补全率 {done}/{total_events} = {done*100//max(total_events,1)}%", flush=True)
    conn.close()


if __name__ == "__main__":
    main()

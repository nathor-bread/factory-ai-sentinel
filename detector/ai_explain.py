"""AI 异常解读（D9）：把结构化检测结果翻译成人能用的判断。

## 这一层解决什么问题

detector 已经能说：`vmc-001 振动 3.90mm/s，基线1.91，偏离+6.2σ，形态突升`

但车间主任真正要的是：**"这什么毛病？要不要停机？先查哪儿？"**

这就是 LLM 的生态位——**不负责发现异常（那是 L1/L2/L3 的活），负责解释异常**。

## 设计原则（三条，都很关键）

1. **RAG 而非闲聊**：把知识库中相关的故障模式卡 + SOP 作为上下文喂给模型，
   让它"基于我们的知识库"回答，而不是凭训练数据自由发挥。
   这样答案可溯源（能指回 FM-XX 卡片）。

2. **强制结构化输出**：要求返回 JSON（可能原因/严重程度/建议动作/依据），
   而不是自由文本。理由：
   - 可入库、可统计、可对比
   - 避免模型话痨
   - 前端/看板能直接渲染

3. **必须带"不确定"字段**：模型要明确说出"信息不足，无法确定"的情况。
   工业场景里，**含糊的正确**比**自信的错误**安全得多。

## 防幻觉措施

- prompt 里明确："若知识库中无对应故障模式，必须说'知识库未覆盖'，不得编造"
- 输出必须引用知识库编号（FM-XX / SOP-XX），无法引用时标 null
- 温度/振动/电流的数值全部从数据库取，不让模型自己算

运行：
    python detector/ai_explain.py --device vmc-001              # 解释最新异常
    python detector/ai_explain.py --device vmc-001 --all        # 解释该设备全部
    python detector/ai_explain.py --event-id 61                 # 指定事件
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import ssl
import sys
import urllib.request
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config" / "equipment.yaml"
KNOWLEDGE_DIR = BASE_DIR / "knowledge"
MODELS_JSON = Path.home() / ".workbuddy" / "models.json"


# ============================================================
# 知识库检索（复用 knowledge/search.py 的逻辑）
# ============================================================

def _parse_frontmatter(text: str):
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            meta[k.strip()] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k.strip()] = v.strip("\"'")
    return meta, text[end + 4:].lstrip("\n")


def retrieve_knowledge(metric: str, device_id: str, top_k: int = 3) -> list[dict]:
    """检索与异常相关的故障模式卡和 SOP。

    检索依据：指标名 + 设备ID（用元数据的 applies_to 过滤）。
    这不是向量检索（M0 阶段用关键词+元数据足够），M1 可替换内部实现。

    ⚠️ 重要：只返回**真实存在的条目**。后续 prompt 会把这份清单明确告诉模型，
    并要求它只能引用清单内的编号——这是防止"引用不存在的 SOP-03"的关键。
    """
    metric_kw = {
        "temperature_c": ["温度", "过热", "冷却", "润滑"],
        "vibration_mm_s": ["振动", "不平衡", "轴承", "松动", "不对中"],
        "current_a": ["电流", "过载", "卡阻"],
    }.get(metric, [metric])

    results = []
    for p in KNOWLEDGE_DIR.rglob("*.md"):
        if p.name.startswith(("TEMPLATE", "README")):
            continue
        meta, body = _parse_frontmatter(p.read_text(encoding="utf-8"))
        applies = meta.get("applies_to", [])
        if isinstance(applies, str):
            applies = [applies]
        if applies and device_id not in applies:
            continue

        score = 0
        title = meta.get("title", p.stem)
        for kw in metric_kw:
            if kw in title:
                score += 5
            score += min(body.count(kw), 8)

        if score > 0:
            results.append({
                "id": meta.get("id", p.stem),
                "type": meta.get("type", "?"),
                "title": title,
                "grade": meta.get("source_grade", "?"),
                "score": score,
                "related_fault_modes": meta.get("related_fault_modes", []),
                "content": body[:1800],
            })

    results.sort(key=lambda x: (x["type"] != "fault-mode", -x["score"]))
    return results[:top_k]


def load_all_kb_ids() -> dict[str, str]:
    """加载知识库全部条目编号 → 标题。用于校验模型引用的编号是否真实存在。"""
    ids = {}
    for p in KNOWLEDGE_DIR.rglob("*.md"):
        if p.name.startswith(("TEMPLATE", "README")):
            continue
        meta, _ = _parse_frontmatter(p.read_text(encoding="utf-8"))
        kid = meta.get("id")
        if kid:
            ids[kid] = meta.get("title", p.stem)
    return ids


def validate_refs(result: dict, valid_ids: dict[str, str]) -> list[str]:
    """校验模型引用的知识库编号是否真实存在。

    返回被修正的引用列表（用于在输出里提示"此处原本是幻觉"）。
    """
    fixes = []

    def check(ref):
        if not ref or ref == "null" or ref is None:
            return ref
        # 模型可能写成 "FM-06" 或 "FM-06 过载与卡阻"，取前半
        code = str(ref).split()[0].strip("[]【】")
        if code in valid_ids:
            return ref
        fixes.append(f"{ref} → 不存在")
        return None

    for cause in result.get("likely_causes", []):
        if isinstance(cause, dict):
            cause["knowledge_ref"] = check(cause.get("knowledge_ref"))

    if result.get("sop_ref"):
        result["sop_ref"] = check(result.get("sop_ref"))

    return fixes


# ============================================================
# 上下文构建
# ============================================================

def build_context(event: dict, snapshot: dict | None, cfg: dict,
                  siblings: dict | None = None) -> dict:
    """构建喂给 LLM 的上下文。所有数值都来自数据库，不让模型自己算。

    参数 siblings：同一时刻该设备**其他指标**的读数。
    为什么需要：知识库里"振动动但温度电流不动=机械松动"这类鉴别规则，
    必须三个指标一起看才能用。只给单一指标，AI 只能说"无法区分"。
    """
    dev_id = event["device_id"]
    dev_info = {}
    for d in cfg["devices"]:
        count = d.get("count_in_cell", 1)
        ids = ([d["id"]] if count == 1 else
               [f"{d['id'].rsplit('-', 1)[0]}-{i:03d}" for i in range(1, count + 1)])
        if dev_id in ids:
            dev_info = {
                "name": d["name"], "model": d["model"],
                "category": d["category"],
                "specs": d["specs"],
                "monitoring_points": [
                    {"metric": p["metric"], "location": p["location"],
                     "rationale": p["rationale"][:200]}
                    for p in d["monitoring"]["points"]
                ],
            }
            break

    ctx = {
        "设备": dev_info,
        "异常事件": {
            "时间": event["ts"],
            "指标": event["metric"],
            "实测值": event["value"],
            "触发规则": event["rule"],
            "等级": event.get("level"),
            "判定依据": event.get("detail"),
        },
    }

    # 同刻其他指标：这是"协同性判断"的依据
    if siblings:
        ctx["同刻其他指标读数"] = {
            "说明": "同一时间点该设备的其他监测指标，用于判断是单指标异常还是多指标协同异常",
            "数据": siblings,
        }

    if snapshot:
        ctx["窗口快照"] = {
            "摘要": snapshot.get("summary"),
            "数据点数": snapshot.get("n_points"),
        }
    return ctx


def load_siblings(factory_db: Path, device_id: str, ts: str,
                  target_metric: str) -> dict:
    """取同一时刻该设备其他指标的值（用于协同性判断）。"""
    try:
        conn = sqlite3.connect(f"file:{factory_db}?mode=ro", uri=True)
        row = conn.execute(
            """SELECT temperature_c, vibration_mm_s, current_a FROM readings
               WHERE device_id=? AND ts LIKE ? LIMIT 1""",
            (device_id, ts[:19] + "%")).fetchone()
        conn.close()
        if not row:
            return {}
        names = ("temperature_c", "vibration_mm_s", "current_a")
        return {n: v for n, v in zip(names, row)
                if v is not None and n != target_metric}
    except sqlite3.OperationalError:
        return {}


# 提示词从 prompts/ 目录加载（改提示词不用改代码）
PROMPTS_DIR = BASE_DIR / "prompts"


def load_prompt(name: str, **kwargs) -> str:
    """加载提示词文件并填充变量。

    使用 str.replace 而非 str.format，避免 JSON 示例中的花括号被误解析。
    """
    text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
    for k, v in kwargs.items():
        text = text.replace("{" + k + "}", str(v))
    return text



def call_llm(messages: list, model_cfg: dict, timeout: int = 120) -> str:
    payload = json.dumps({
        "model": model_cfg["id"],
        "messages": messages,
        "max_tokens": 1200,
        "temperature": 0.2,     # 低温度：工业诊断要稳定，不要"创意"
        "stream": False,
    }).encode()

    # model_scope 等端点 url 可能缺 /chat/completions 后缀，自动补全
    url = model_cfg["url"].rstrip("/")
    if not url.endswith("chat/completions"):
        url = url + "/chat/completions"

    req = urllib.request.Request(url, data=payload, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {model_cfg['apiKey']}",
    })
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        d = json.loads(r.read().decode())
        return d["choices"][0]["message"]["content"]


def explain(event: dict, snapshot: dict | None, cfg: dict, model_cfg: dict,
            factory_db: Path | None = None) -> dict:
    """对单条异常事件做 AI 解读。"""
    kb = retrieve_knowledge(event["metric"], event["device_id"])
    siblings = (load_siblings(factory_db, event["device_id"], event["ts"], event["metric"])
                if factory_db else {})
    ctx = build_context(event, snapshot, cfg, siblings)
    all_ids = load_all_kb_ids()

    kb_text = "\n\n".join(
        f"=== [{k['id']}] {k['title']}（类型{k['type']}，可信度{k['grade']}）===\n{k['content']}"
        for k in kb
    ) or "（知识库中无相关条目）"

    # 明确告知"可引用的编号白名单"——这是防幻觉最有效的手段
    id_whitelist = "、".join(sorted(all_ids.keys()))

    system_msg = load_prompt("diagnose-system.md")
    user_msg = load_prompt(
        "diagnose-user-template.md",
        context_json=json.dumps(ctx, ensure_ascii=False, indent=2),
        knowledge_text=kb_text,
        id_whitelist=id_whitelist,
    )

    raw = call_llm([
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ], model_cfg)

    text = raw.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    try:
        result = json.loads(text.strip())
    except json.JSONDecodeError:
        result = {"parse_error": True, "raw": raw[:800]}

    # 校验引用真实性（拦截幻觉编号）
    ref_fixes = validate_refs(result, all_ids) if not result.get("parse_error") else []

    result["_meta"] = {
        "device_id": event["device_id"],
        "metric": event["metric"],
        "rule": event["rule"],
        "knowledge_used": [k["id"] for k in kb],
        "model": model_cfg["id"],
        "invalid_refs_rejected": ref_fixes,   # 被拦下的幻觉引用
    }
    return result


# ============================================================
# 数据加载
# ============================================================

def load_events(db: Path, device_id: str | None = None,
                event_id: int | None = None, limit: int = 5) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    if event_id:
        rows = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchall()
    elif device_id:
        rows = conn.execute(
            "SELECT * FROM events WHERE device_id=? ORDER BY id DESC LIMIT ?",
            (device_id, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def load_snapshot_for(db: Path, device_id: str, metric: str) -> dict | None:
    """取该设备该指标最近的快照。

    容错：快照功能是后加的，旧数据库可能没有 events_snapshot 表。
    此时优雅降级为 None（AI 解读仍可基于事件本身 + 知识库进行，
    只是少了趋势上下文，置信度会相应降低）。
    """
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT * FROM events_snapshot WHERE device_id=? AND metric=?
               ORDER BY id DESC LIMIT 1""", (device_id, metric)).fetchone()
        conn.close()
        return dict(row) if row else None
    except sqlite3.OperationalError:
        # 表不存在（快照功能启用前的旧库）
        return None


def persist_interpretation(db: Path, ev: dict, result: dict) -> None:
    """把一条 AI 解读写进 ai_interpretations 表（幂等：同 event_id 重复跑则更新）。

    列映射：
      cause    ← 可能原因（拼接 likely_causes 的「原因[知识引用]」）
      actions  ← 建议动作（拼接 next_actions）
      sop      ← 对应SOP（sop_ref，无则空）
      其余列   ← 事件本身字段（event_id/ts/device_id/metric/value/rule）

    v2.2 改动：表不存在时自动建（CREATE TABLE IF NOT EXISTS），
    避免 detector.py 首次跑 --once 清库后 ai_interpretations 表缺失导致 INSERT 失败。
    """
    cause_parts = []
    for c in result.get("likely_causes", []):
        ref = c.get("knowledge_ref") or "无知识库依据"
        cause_parts.append(f"{c.get('cause')} [{ref}]")
    cause = "；".join(cause_parts) or "（未给出）"

    actions = "；".join(result.get("next_actions", [])) or "（未给出）"
    sop = result.get("sop_ref") or ""

    conn = sqlite3.connect(db)
    # 幂等建表（老库已有则跳过，新库自动建）
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_interpretations (
        event_id   INTEGER PRIMARY KEY,
        ts         TEXT,
        device_id  TEXT,
        metric     TEXT,
        value      REAL,
        rule       TEXT,
        severity   TEXT,
        cause      TEXT,
        actions    TEXT,
        confidence TEXT,
        sop        TEXT,
        created_at TEXT DEFAULT (datetime('now'))
    )""")
    conn.execute(
        """INSERT INTO ai_interpretations
             (event_id, ts, device_id, metric, value, rule,
              severity, cause, actions, confidence, sop)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(event_id) DO UPDATE SET
             severity=excluded.severity, cause=excluded.cause,
             actions=excluded.actions, confidence=excluded.confidence,
             sop=excluded.sop""",
        (ev["id"], ev.get("ts"), ev["device_id"], ev["metric"],
         ev.get("value"), ev.get("rule"),
         result.get("severity"), cause, actions,
         result.get("confidence"), sop))
    conn.commit()
    conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 异常解读（D9）")
    parser.add_argument("--db", default="data/detector.db")
    parser.add_argument("--factory-db", default="data/factory.db")
    parser.add_argument("--device", help="设备ID，如 vmc-001")
    parser.add_argument("--event-id", type=int, help="指定事件ID")
    parser.add_argument("--limit", type=int, default=3, help="最多解读几条")
    parser.add_argument("--model", type=int, default=0, help="models.json 中的索引")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    parser.add_argument("--no-persist", action="store_true",
                       help="只打印不落库（默认会把解读写入 ai_interpretations 表）")
    args = parser.parse_args()

    db = Path(args.db)
    if not db.exists():
        sys.exit(f"数据库不存在: {db}")

    cfg = yaml.safe_load(open(CONFIG_PATH, encoding="utf-8"))
    models = json.load(open(MODELS_JSON, encoding="utf-8"))
    if args.model >= len(models):
        sys.exit(f"模型索引 {args.model} 越界（共 {len(models)} 个）")
    model_cfg = models[args.model]

    events = load_events(db, args.device, args.event_id, args.limit)
    if not events:
        sys.exit("没有找到异常事件（先让 detector 检出异常）")

    if not args.json:
        print(f"模型: {model_cfg['id']}")
        # 说明取数口径，避免误以为解读的是别的事件
        if args.event_id:
            print(f"取数方式: 指定事件 #{args.event_id}")
        elif args.device:
            print(f"取数方式: {args.device} 的**最新** {len(events)} 条事件"
                  f"（如需特定指标，用 --event-id 精确指定）")
        else:
            print(f"取数方式: 全库最新 {len(events)} 条事件")
        print("=" * 64)

    for ev in events:
        snap = load_snapshot_for(db, ev["device_id"], ev["metric"])
        try:
            result = explain(ev, snap, cfg, model_cfg, Path(args.factory_db))
        except Exception as e:
            result = {"error": f"{type(e).__name__}: {e}"}

        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            continue

        print(f"\n【事件 #{ev['id']}】{ev['ts'][11:19]}  {ev['device_id']}  {ev['metric']}")
        print(f"  实测 {ev['value']:.2f} | 规则 {ev['rule']} | 等级 {ev.get('level')}")
        if ev.get("detail"):
            print(f"  判定依据: {ev['detail']}")
        if snap:
            print(f"  快照: {snap['summary']}")
        print()

        if "error" in result or result.get("parse_error"):
            print(f"  ❌ 解读失败: {result.get('error') or result.get('raw', '')[:300]}")
            continue

        print(f"  ▶ 严重程度: {result.get('severity')} —— {result.get('severity_reason')}")
        print(f"  ▶ 可能原因:")
        for c in result.get("likely_causes", []):
            ref = c.get("knowledge_ref") or "无知识库依据"
            print(f"      • {c.get('cause')}")
            print(f"        证据: {c.get('evidence')}  [{ref}]")
        print(f"  ▶ 建议动作:")
        for a in result.get("next_actions", []):
            print(f"      {a}")
        print(f"  ▶ 置信度: {result.get('confidence')} —— {result.get('confidence_reason')}")
        print(f"  ▶ 不确定处: {result.get('uncertainty')}")
        print(f"  ▶ 知识缺口: {result.get('knowledge_gap')}")
        if result.get("sop_ref"):
            print(f"  ▶ 对应SOP: {result['sop_ref']}")
        else:
            print(f"  ▶ 对应SOP: （知识库暂无对应处置流程）")
        # 幻觉拦截提示
        rejected = result.get("_meta", {}).get("invalid_refs_rejected", [])
        if rejected:
            print(f"  ⚠ 已拦截不存在的知识库引用: {', '.join(rejected)}")
        print("-" * 64)

        # ---- 落库：把解读写进 ai_interpretations，供 Grafana「AI 解读」面板展示 ----
        if not args.no_persist and not args.json:
            persist_interpretation(db, ev, result)


if __name__ == "__main__":
    main()
"""知识库检索工具（M0 版：关键词检索 + 元数据过滤）。

设计说明：
- M0 用关键词 + frontmatter 元数据过滤，零外部依赖
- 接口设计为 M1 向量检索的兼容形态：search(query) -> list[Entry]
  升级到向量库时只替换内部实现，调用方不动
- 支持按故障模式/适用设备/等级/类型过滤

用法：
    python knowledge/search.py "振动 温度"           # 关键词检索
    python knowledge/search.py "排气温度" --device ac-001
    python knowledge/search.py "轴承" --type fault-mode
    python knowledge/search.py --list                # 列出全部条目
    python knowledge/search.py --stats               # 知识库统计
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

KNOWLEDGE_DIR = Path(__file__).resolve().parent


# ============================================================
# 条目模型（M1 换向量库时保持此结构不变）
# ============================================================

@dataclass
class Entry:
    path: Path
    id: str
    type: str
    title: str
    meta: dict
    body: str
    score: float = 0.0
    matched_terms: list[str] = field(default_factory=list)


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """解析 YAML frontmatter。无 frontmatter 时返回空元数据。"""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    raw = text[3:end]
    body = text[end + 4:].lstrip("\n")

    meta = {}
    # 简易 YAML 解析（避免引入依赖）：只支持 key: value 和 key: [a, b]
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if val.startswith("[") and val.endswith("]"):
            meta[key] = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
        else:
            meta[key] = val.strip("\"'")
    return meta, body


def load_entries() -> list[Entry]:
    """加载知识库全部 Markdown 条目。"""
    entries = []
    for p in sorted(KNOWLEDGE_DIR.rglob("*.md")):
        if p.name.startswith(("TEMPLATE", "README")):
            continue
        text = p.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(text)
        entries.append(Entry(
            path=p,
            id=meta.get("id", p.stem),
            type=meta.get("type", "unknown"),
            title=meta.get("title", p.stem),
            meta=meta,
            body=body,
        ))
    return entries


# ============================================================
# 检索（M0 实现；M1 替换为向量相似度）
# ============================================================

# 同义词归并：让"振动大"能命中"振动烈度超标"这类表述
SYNONYMS = {
    "振动": ["振动", "抖动", "震动", "vibration", "烈度"],
    "温度": ["温度", "发热", "烫", "过热", "温升", "temperature"],
    "电流": ["电流", "current", "过载", "负载"],
    "轴承": ["轴承", "bearing", "滚珠", "滚道"],
    "噪声": ["噪声", "异响", "声音", "噪音"],
    "漏油": ["漏油", "渗油", "油污"],
}


def expand_terms(query: str) -> list[str]:
    """把查询词扩展为同义词组。

    处理策略：
    1. 先按分隔符切分
    2. 每个词若含同义词根（如"振动大"含"振动"），拆出词根并扩展同义词
    3. 同时保留原词，避免丢失精准匹配
    """
    terms = [t.strip() for t in re.split(r"[\s,，、]+", query) if t.strip()]
    expanded = []
    for t in terms:
        expanded.append(t)
        # 尝试从原词中识别已知词根（"振动大" → 命中"振动"词根）
        for key, syns in SYNONYMS.items():
            hit = [s for s in syns if s in t] or ([s for s in syns if t in s])
            if hit:
                expanded.extend(syns)
                break
    return list(dict.fromkeys(expanded))  # 去重保序


def search(query: str, entries: list[Entry],
           device: str | None = None, etype: str | None = None) -> list[Entry]:
    """关键词检索 + 元数据过滤。

    M1 升级向量库时，只需把词频打分换成向量相似度，签名不变。
    """
    terms = expand_terms(query)
    results = []

    for e in entries:
        # 元数据过滤
        if device:
            applies = e.meta.get("applies_to", [])
            if isinstance(applies, str):
                applies = [applies]
            if device not in applies:
                continue
        if etype and e.type != etype:
            continue

        # 词频打分：标题权重×5，元数据×3，正文×1
        score = 0.0
        matched = []
        title_lower = e.title.lower()
        body_lower = e.body.lower()
        meta_str = str(e.meta).lower()

        for t in terms:
            tl = t.lower()
            if tl in title_lower:
                score += 5
                matched.append(t)
            if tl in meta_str:
                score += 3
                if t not in matched:
                    matched.append(t)
            count = body_lower.count(tl)
            if count:
                score += min(count, 10) * 1  # 单term最多计10分，避免长文占优
                if t not in matched:
                    matched.append(t)

        if score > 0:
            e.score = score
            e.matched_terms = matched
            results.append(e)

    results.sort(key=lambda x: x.score, reverse=True)
    return results


# ============================================================
# 输出
# ============================================================

def print_entry(e: Entry, verbose: bool = False) -> None:
    grade = e.meta.get("source_grade", "?")
    print(f"\n【{e.id}】{e.title}")
    print(f"  类型={e.type}  等级={grade}  匹配={','.join(e.matched_terms)}  分数={e.score:.0f}")
    print(f"  文件={e.path.relative_to(KNOWLEDGE_DIR.parent)}")

    if not verbose:
        # 打印摘要：取正文前 3 个非空表格行或段落
        lines = [l for l in e.body.splitlines()
                 if l.strip() and not l.startswith(("---", "#"))]
        for l in lines[:4]:
            print(f"  │ {l[:110]}")
    else:
        print("\n" + "-" * 60)
        print(e.body)
        print("-" * 60)


def cmd_stats(entries: list[Entry]) -> None:
    from collections import Counter
    print("=" * 56)
    print("知识库统计")
    print("=" * 56)
    print(f"条目总数: {len(entries)}")

    by_type = Counter(e.type for e in entries)
    print("\n按类型:")
    for t, n in by_type.most_common():
        print(f"  {t:15s} {n} 条")

    by_grade = Counter(e.meta.get("source_grade", "?") for e in entries)
    print("\n按可信度等级:")
    grade_desc = {"A": "国际/国家标准", "B": "厂商公开资料", "C": "行业做法", "D": "工程假设"}
    for g, n in sorted(by_grade.items()):
        print(f"  {g} 级 ({grade_desc.get(g, '?'):15s}) {n} 条")

    print("\n条目清单:")
    for e in entries:
        print(f"  {e.id:12s} {e.meta.get('source_grade','?'):2s} {e.title}")


def main() -> None:
    parser = argparse.ArgumentParser(description="知识库检索（M0 关键词版）")
    parser.add_argument("query", nargs="?", default="", help="检索关键词")
    parser.add_argument("--device", help="按适用设备过滤，如 vmc-001")
    parser.add_argument("--type", dest="etype",
                        choices=["fault-mode", "sop", "reference", "equipment"],
                        help="按条目类型过滤")
    parser.add_argument("--full", action="store_true", help="显示完整内容")
    parser.add_argument("--list", action="store_true", help="列出全部条目")
    parser.add_argument("--stats", action="store_true", help="知识库统计")
    parser.add_argument("--top", type=int, default=5, help="最多返回条数")
    args = parser.parse_args()

    entries = load_entries()
    if not entries:
        sys.exit("知识库为空（knowledge/ 下没有条目）")

    if args.stats:
        cmd_stats(entries)
        return

    if args.list or not args.query:
        print(f"知识库共 {len(entries)} 条:\n")
        for e in entries:
            print(f"  {e.id:12s} [{e.type:10s}] {e.meta.get('source_grade','?'):2s} "
                  f"{e.title}")
        print("\n提示：用 search.py \"关键词\" 检索内容")
        return

    results = search(args.query, entries, args.device, args.etype)
    if not results:
        print(f"未找到与「{args.query}」相关的条目。")
        print("建议：换用更通用的词（如 '振动' '温度' '电流' '轴承'）")
        return

    print(f"找到 {len(results)} 条（显示前 {min(args.top, len(results))} 条）")
    for e in results[:args.top]:
        print_entry(e, verbose=args.full)


if __name__ == "__main__":
    main()
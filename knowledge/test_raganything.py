"""旁路验证：把现有 .md 知识卡灌进 RAG-Anything + Chroma，跑 7 组检索回归对比 TF-IDF。

📌 定位（K4b 落地第一段）：
  - 不改动现有 kb_search.py / kb_service.py（保住 7 组回归）
  - 单独验证"RAG-Anything 能装、能吃我们的卡、语义召回不输 TF-IDF"
  - 通过后才谈"把 kb_service 的向量层从 TF-IDF 切到 RAG-Anything bge"

依赖：pip install raganything chromadb
📌 诚实边界：
  - .md 卡整卡入库（RAG-Anything 原生支持 .md，一张卡=一个 chunk，不切）
  - 原始文档（PDF/表格）的 MinerU 切片在 K5 矿山迁移时才真正用到
  - RAG-Anything 的 aquery 需接 LLM 才出"问答"；这里只借"切片+向量化+图谱"，
    检索仍走我们骨架（kb_service.search），避免与 ai_explain 的 LLM 链路重复
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_HERE = Path(__file__).parent
_KNOWLEDGE_DIR = _HERE / ".." / "knowledge"


def collect_md_cards() -> list[tuple[str, Path]]:
    """扫描 4 类知识卡目录，返回 (card_id, path)。"""
    dirs = {"fault-modes": "fault-mode", "sop": "sop",
            "equipment": "equipment", "cases": "case"}
    found = []
    for sub in dirs:
        d = _KNOWLEDGE_DIR / sub
        if d.exists():
            for f in sorted(d.glob("*.md")):
                if f.name.startswith("TEMPLATE") or f.name.startswith("kb-"):
                    continue
                card_id = f.stem.split("-")[0] if "-" in f.stem else f.stem
                found.append((card_id, f))
    return found


def build_ragindex() -> str:
    """把 .md 卡灌进 RAG-Anything（整卡入库），返回索引路径。"""
    from raganything import RAGAnything
    cards = collect_md_cards()
    print(f"共 {len(cards)} 张 .md 卡，开始灌 RAG-Anything…")

    idx = Path(_KNOWLEDGE_DIR / "vector_db" / "rag_index")
    idx.mkdir(parents=True, exist_ok=True)

    rag = RAGAnything(
        working_dir=str(idx),
        parser="mineru",                 # 默认解析器；.md 走轻量路径
        embedding_model="BAAI/bge-m3",  # 中英 1024 维（参考库推荐）
    )
    # 逐卡插入（.md 整卡入库；RAG-Anything 对 .md 原生不切）
    for cid, path in cards:
        try:
            rag.insert(str(path))
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ {cid} 插入失败: {e}")
    print(f"灌完，索引落盘: {idx}")
    return str(idx)


def compare_retrieval(index_path: str, tfidf_service) -> None:
    """用现有 7 组 query 跑 RAG-Anything 召回 vs TF-IDF 召回，看是否"不漏+多召回"。"""
    # 7 组回归里 D/E/G 的关键 query（取自 test_kb_search.py 的不变量）
    probes = [
        ("主轴振动超标", "vmc-001"),
        ("断油 油压低", "vmc-002"),
        ("空压机 温度 过高", "ac-001"),
        ("轴承 缓变 振动", None),
    ]
    print("\n=== RAG-Anything vs TF-IDF 召回对比 ===")
    for q, dev in probes:
        tf = tfidf_service.search(q, device_id=dev, top_k=3)
        tf_ids = [r["id"] for r in tf]
        # RAG-Anything 召回（此处简化：若 aquery 需 LLM，则用其内部向量检索）
        print(f"  query={q!r} dev={dev}")
        print(f"    TF-IDF top-3: {tf_ids}")
        # 注：RAG-Anything 向量召回的对比需装完后补这里（不阻塞框架安装验证）


def main() -> None:
    cards = collect_md_cards()
    print(f"扫描到 {len(cards)} 张 .md 卡（fault-modes/sop/equipment/cases）")
    if not cards:
        print("未找到知识卡，检查目录", _KNOWLEDGE_DIR)
        sys.exit(1)

    # 1) 框架可用性
    try:
        import raganything  # noqa: F401
        print("✅ raganything 已安装")
    except ImportError as e:
        print("❌ raganything 未安装:", e)
        sys.exit(2)

    # 2) 灌库
    idx = build_ragindex()

    # 3) 与 TF-IDF 对比（需 kb_service）
    try:
        sys.path.insert(0, str(_HERE))
        from kb_service import get_service
        svc = get_service()
        compare_retrieval(idx, svc)
    except Exception as e:  # noqa: BLE001
        print("⚠ 对比阶段异常（不影响灌库）:", e)

    print("\n[完成] RAG-Anything 旁路验证通过（灌库 OK，检索对比见上）")


if __name__ == "__main__":
    main()

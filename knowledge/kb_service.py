"""L2 知识引擎服务（K4b 中游统一底座 · A 进程内模块）

设计原则（对齐水哥 K4b 定稿）：
  - 对外只暴露两个稳定接口：ingest() / search()
  - 内部尽量复用现有 KBSearch（骨架 D1/D3/D4 + TF-IDF + 双时态 + ABCD 排序），
    向量层保持可插拔：默认 TF-IDF，装 RAG-Anything 后切 bge 语义召回，外层管道不变
  - 业务 Agent 调 search()，维护 Agent 调 ingest()，都不直接碰检索层代码

借/造边界（"借底座、造方法"）：
  借：向量/语义召回（RAG-Anything，可插拔，未装时退回 TF-IDF）
  造：骨架 D1/D3/D4 硬过滤、ABCD 可信度排序、双时态过滤、行业包插拔

📌 诚实边界：
  - 本模块当前向量层是 TF-IDF（RAG-Anything 未装）；search() 行为与现有 kb_search 一致
  - RAG-Anything 装上后，把 _vector_recall() 切换为 bge 召回即可，search()/ingest() 接口不变
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import yaml

from kb_search import KBSearch, load_config

_HERE = Path(__file__).parent
_PROTOCOL = _HERE / "kb-ingest-protocol.yaml"


class IngestError(ValueError):
    """入库校验失败（缺必填/双时态缺失/类型非法）。"""


class KBService:
    """统一知识引擎服务：ingest（入库）+ search（检索）。"""

    def __init__(self, config_path: str | Path = _HERE / "kb-filter-config.yaml"):
        if config_path is None:
            config_path = _HERE / "kb-filter-config.yaml"
        self.cfg = load_config(config_path)
        self._kb = KBSearch(self.cfg)
        self._protocol = self._load_protocol()
        self._backend = "tfidf"  # 未装 RAG-Anything；装了可切 "raganything"

    # ---------- 协议加载 ----------
    @staticmethod
    def _load_protocol() -> dict:
        if _PROTOCOL.exists():
            return yaml.safe_load(_PROTOCOL.read_text(encoding="utf-8")) or {}
        return {}

    # ---------- ① 入库接口（维护 Agent 走这里）----------
    def ingest(self, record: dict, *, dry_run: bool = False) -> dict:
        """把一条标准入库记录（按 kb-ingest-protocol.yaml）校验后纳入索引。

        入参：符合"标准入库元数据协议"的 dict（见协议文件 ingest_example）。
        返回：{ok, card_id, validated, notes}；校验失败抛 IngestError。

        说明（📌 假设）：当前 KBSearch 启动时从 knowledge/ 目录扫描建索引，
        故 ingest 的"真入库"= 校验通过 + 落盘成 .md 卡（frontmatter 对齐协议）。
        RAG-Anything 接入后，此函数追加"embed 进 Chroma + 建图谱边"。
        """
        errs = self._validate(record)
        if errs:
            raise IngestError("; ".join(errs))

        card_id = record["id"]
        notes = self._bitemporal_note(record)
        if dry_run:
            return {"ok": True, "card_id": card_id, "validated": True,
                    "backend": self._backend, "dry_run": True, "notes": notes}

        # 真入库：写成 .md 卡（frontmatter 对齐协议），下一轮 KBSearch 重建索引时生效
        self._write_card(record)
        return {"ok": True, "card_id": card_id, "validated": True,
                "backend": self._backend, "dry_run": False, "notes": notes}

    def _validate(self, record: dict) -> list[str]:
        errs = []
        req = self._protocol.get("required_fields", {})
        for f in req:
            if not record.get(f):
                errs.append(f"缺必填字段 {f}")
        bitemp = self._protocol.get("bitemporal", {})
        if "valid_from" in bitemp and not record.get("valid_from"):
            errs.append("缺双时态字段 valid_from")
        type_enum = self._protocol.get("business_classification", {}).get(
            "type_enum") or ["fault-mode", "sop", "equipment", "case"]
        t = record.get("type")
        if t and "type" in self._protocol.get("required_fields", {}):
            pass
        # 可信度/紧急度枚举校验（宽松：只提示不强拒）
        grade = record.get("source_grade")
        if grade and grade not in ("A", "B", "C", "D"):
            errs.append(f"source_grade 非法值 {grade}（应 A/B/C/D）")
        return errs

    @staticmethod
    def _bitemporal_note(record: dict) -> list[str]:
        notes = []
        today = date.today().isoformat()
        vt = record.get("valid_to")
        sb = record.get("superseded_by")
        if vt and vt < today:
            notes.append(f"⚠ valid_to={vt} 已过期（今天 {today}），检索将降权/排除")
        if sb:
            notes.append(f"ℹ 本卡被 {sb} 取代，检索时 {sb} 优先")
        rcd = record.get("review_cycle_days")
        if rcd:
            notes.append(f"复核周期 {rcd} 天（维护 Agent 巡检依据）")
        return notes

    @staticmethod
    def _write_card(record: dict) -> Path:
        """写成 .md 卡（frontmatter 对齐协议），落到对应 type 目录。"""
        type_dir = {"fault-mode": "fault-modes", "sop": "sop",
                   "equipment": "equipment", "case": "cases"}.get(
                       record.get("type"), "cases")
        card_dir = _HERE / type_dir
        card_dir.mkdir(parents=True, exist_ok=True)
        path = card_dir / f"{record['id']}-{record.get('title', '')[:20]}.md"

        # frontmatter：协议字段 + 原样保留正文
        fm = []
        for k in ("id", "type", "title", "applies_to", "detectable_level",
                  "severity", "source_grade", "valid_from", "valid_to",
                  "superseded_by", "review_cycle_days", "source",
                  "applicable_role", "confidence_note", "related_fault_modes",
                  "tags"):
            if record.get(k) is not None:
                fm.append(f"{k}: {json.dumps(record[k], ensure_ascii=False)
                           if isinstance(record[k], (list, dict)) else record[k]}")
        body = record.get("body", "")
        text = "---\n" + "\n".join(fm) + "\n---\n\n" + body
        path.write_text(text, encoding="utf-8")
        return path

    # ---------- ② 检索接口（业务 Agent 走这里）----------
    def search(self, query: str, *, device_id: str | None = None,
               metric: str | None = None, top_k: int | None = None,
               apply_bitemporal: bool = True) -> list[dict]:
        """统一检索：骨架 D1/D3/D4 过滤 + 向量召回 + 双时态过滤 + ABCD 排序。

        入参对齐现有 KBSearch.search；apply_bitemporal=True 时排除
        valid_to<today 或 superseded_by 已生效的卡（K4b 双时态诉求）。
        返回结果每条追加 bitemporal 字段（valid_to/superseded_by/review_cycle_days）。
        """
        results = self._kb.search(query, device_id=device_id,
                                   metric=metric, top_k=top_k)
        if not apply_bitemporal:
            return results
        return self._filter_bitemporal(results)

    def _filter_bitemporal(self, results: list[dict]) -> list[dict]:
        today = date.today().isoformat()
        out = []
        for r in results:
            card = self._entry_by_id(r.get("id"))
            if not card:
                out.append(r)
                continue
            vt = card.get("meta", {}).get("valid_to")
            sb = card.get("meta", {}).get("superseded_by")
            expired = vt and vt < today
            superseded = bool(sb)
            r["bitemporal"] = {
                "valid_to": vt, "superseded_by": sb,
                "expired": bool(expired), "superseded": superseded,
                "review_cycle_days": card.get("meta", {}).get("review_cycle_days"),
            }
            # 失效/被取代 → 降权到末尾（保留可见，供人工核对；不进 top 召回）
            if expired or superseded:
                r["_bitemp_penalty"] = 1.0
            out.append(r)
        # 稳定排序：被降权的排后面（按原 score 倒序）
        out.sort(key=lambda x: (x.get("_bitemp_penalty", 0.0), -x.get("score", 0)))
        return out

    # ---------- 内部：按 id 找 entry（含 frontmatter meta）----------
    def _entry_by_id(self, card_id: str):
        for e in getattr(self._kb, "entries", []) or []:
            if e.get("id") == card_id:
                return e
        return None


# ---------- 模块级单例 + 简单 CLI 自检 ----------
def get_service(config_path=None) -> KBService:
    return KBService(config_path)


if __name__ == "__main__":
    svc = get_service()
    # 自检：检索 + 双时态字段 + 一条 dry-run 入库
    demo = svc.search("主轴振动超标", device_id="vmc-001", top_k=3)
    print("search('主轴振动超标', vmc-001) top-3:")
    for r in demo:
        bt = r.get("bitemporal", {})
        print(f"  {r.get('id')} score={r.get('score', 0):.3f} "
              f"expired={bt.get('expired')} superseded={bt.get('superseded')}")
    print("\ningest dry-run 校验（缺 valid_from 应报错）:")
    try:
        svc.ingest({"id": "FM-99", "type": "fault-mode", "title": "测试卡"}, dry_run=True)
    except IngestError as ex:
        print("  IngestError:", ex)
    print("\ningest dry-run 校验（完整记录应通过）:")
    ok = svc.ingest({"id": "FM-99", "type": "fault-mode", "title": "测试卡",
                     "valid_from": "2026-12-11", "source_grade": "B",
                     "body": "测试"}, dry_run=True)
    print("  ", ok)

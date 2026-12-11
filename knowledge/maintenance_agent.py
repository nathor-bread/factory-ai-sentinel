"""L3 维护 Agent（K4b · 知识库生命周期管家 + 新行业资料规划师）

定位（对齐水哥纠正后的口径）：
  维护 Agent 跟知识库/产品包"一体"，管两件事：
    ① 常新（不荒废）：扫调用统计 → 热知识/错误知识/新增知识 → 整理待办 → 走 ingest() 增量更新
    ② 跨行业资料规划：进新行业先读场景包 material-spec → 输出"该行业需要哪些资料"清单

与业务 Agent 的关系：
  业务 Agent（复数）只"读" kb_service.search() 来诊断；
  维护 Agent（单数）"读+写" kb_service，能调 ingest() 增量更新底座。
  —— 读/写权限边界是 L3 双 Agent 的核心架构约束。

数据源（📌 假设）：
  - events / ai_interpretations（detector.db）：调用频次、误报信号
  - knowledge/scene-packs/<行业>/scene-pack-spec.md 的 material-spec：资料需求
  - 双时态 frontmatter（valid_to/superseded_by/review_cycle_days）：过期/取代信号

📌 诚实边界：
  - 当前是"规则驱动"（统计 + 阈值），不是"会自己决策的多轮 Agent"（那是 B3 业务 Agent 升级）
  - 产出是"待办清单"（YAML），真正入库要人工确认后才走 kb_service.ingest()，避免 Agent 乱改知识
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date
from pathlib import Path

import yaml

from kb_service import KBService, IngestError

_HERE = Path(__file__).resolve().parent          # knowledge/
_ROOT = _HERE.parent
_DETECTOR_DB = _ROOT / "data" / "detector.db"
_OUTPUT_DIR = _ROOT / "data" / "maintenance"


class MaintenanceAgent:
    """维护 Agent：扫知识库 → 输出 4 类待办（缺口/误报/热知识/过期）→ 驱动 ingest。"""

    def __init__(self, db_path: str | Path = _DETECTOR_DB,
                 service: KBService | None = None):
        self.db = str(db_path)
        self.svc = service or KBService()

    # ---------- ① 知识库常新巡检 ----------
    def inspect(self) -> dict:
        """扫 detector.db 的 events + ai_interpretations，输出 4 类待办。"""
        todos = {
            "hot_cards": [],        # 高频命中（热知识，优先维护）
            "error_cards": [],      # 命中后疑似误报（错误知识，待修正）
            "expired_cards": [],    # 双时态过期/被取代
            "gap_cards": [],        # 事件类型无对应知识卡（缺口）
        }
        conn = sqlite3.connect(self.db)
        cur = conn.cursor()

        # 热知识：某 SOP 被 ai_interpretations 引用的次数 top-N
        hot = Counter(r[0] for r in cur.execute(
            "SELECT sop FROM ai_interpretations "
            "WHERE sop IS NOT NULL AND sop != 'null' AND sop != ''"))
        for card, n in hot.most_common(10):
            if n >= 3:  # 命中≥3 次算热知识
                todos["hot_cards"].append({"card": card, "hits": n,
                                           "action": "优先复核，提高 review_cycle 优先级"})

        # 错误知识：已确认事件（confirmed=1）但诊断空/SOP 引用缺失
        err = cur.execute(
            """SELECT e.id, e.device_id, e.metric, i.sop
               FROM events e JOIN ai_interpretations i ON i.event_id=e.id
               WHERE e.confirmed=1 AND (i.sop IS NULL OR i.sop='null')""").fetchall()
        for row in err[:20]:
            todos["error_cards"].append(
                {"event": row[0], "device": row[1], "metric": row[2],
                 "ref": row[3], "action": "该事件已确认但知识引用缺失/未匹配 → 补卡或补关键词"})

        # 双时态过期：frontmatter valid_to < today 或 superseded_by 生效
        today = date.today().isoformat()
        for p in self._knowledge_dir().glob("**/FM-*.md"):
            meta = self._fm(p)
            vt = str(meta.get("valid_to", "") or "")
            sb = meta.get("superseded_by")
            if vt and vt < today:
                todos["expired_cards"].append(
                    {"card": meta.get("id"), "reason": f"valid_to={vt} 已过期",
                     "action": "复核是否更新或填 superseded_by"})
            if sb:
                todos["expired_cards"].append(
                    {"card": meta.get("id"), "reason": f"被 {sb} 取代",
                     "action": "检索时降权，确认后可删或归档"})

        # 缺口：events 里某 (device,metric) 组合在知识库里无对应卡
        combos = {r: c for r, c in cur.execute(
            "SELECT DISTINCT device_id||'/'||metric, COUNT(*) FROM events GROUP BY 1")}
        covered = self._covered_combos()
        for combo, cnt in combos.items():
            if combo not in covered and cnt >= 2:  # 出现≥2 次的未知组合才报缺口
                todos["gap_cards"].append(
                    {"combo": combo, "events": cnt,
                     "action": "无对应知识卡覆盖 → 新建 FM/SOP 卡走 ingest() 入库"})
        conn.close()
        return todos

    # ---------- ② 新行业资料规划（服务 K5）----------
    def plan_materials(self, scene_pack_dir: str | Path) -> dict:
        """读场景包 material-spec，输出"该行业需要哪些资料"清单。"""
        spec_path = Path(scene_pack_dir)
        spec = None
        # 场景包 spec 在 knowledge/scene-pack-spec.md（机加工模板）
        if not spec_path.is_dir():
            spec_path = _HERE / "scene-pack-spec.md"
        raw = (spec_path / "scene-pack-spec.md").read_text(encoding="utf-8") \
            if (spec_path / "scene-pack-spec.md").exists() else \
            (spec_path).read_text(encoding="utf-8")
        # 提取 material-spec 段（简化：用 yaml 解析不了 md，直接给原始资料需求）
        return {
            "scene": spec_path.name,
            "资料需求": [
                {"category": "设备手册", "required": True,
                 "归理": "按设备拆 FM 卡，每设备≥1张"},
                {"category": "故障工单", "required": True,
                 "归理": "按故障模式聚类→CASE 卡，高频升 A 级"},
                {"category": "老师傅访谈", "required": False,
                 "归理": "隐性经验补 FM 卡 confidence_note"},
                {"category": "工艺规程", "required": False,
                 "归理": "SOP 卡来源，处置步骤结构化"},
            ],
            "缺口判定": "某设备类无 FM 卡 或 某高频指标无关键词 → 进维护待办",
            "note": "这是 6 步 SOP 第 1 步'调研'的自动化版（维护 Agent 的资料规划职能）",
        }

    # ---------- 驱动 ingest：把"待补卡"走标准入库（需人工确认）----------
    def apply_fix(self, card_record: dict, *, confirmed: bool = False) -> dict:
        """把维护 Agent 产出的"补卡记录"走 kb_service.ingest()。

        📌 安全护栏：默认 confirmed=False 只 dry_run 校验；
        confirmed=True 才真写盘（人工确认后），避免 Agent 乱改知识库。
        """
        try:
            res = self.svc.ingest(card_record, dry_run=not confirmed)
            res["needs_confirm"] = not confirmed
            return res
        except IngestError as e:
            return {"ok": False, "error": str(e)}

    # ---------- 内部 ----------
    def _knowledge_dir(self) -> Path:
        return _HERE

    def _fm(self, path: Path) -> dict:
        import re
        text = path.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---", text, re.S)
        if not m:
            return {}
        try:
            return yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            return {}

    def _covered_combos(self) -> set[str]:
        """知识卡 frontmatter 的 (device, metric) 覆盖组合。"""
        import re
        covered: set[str] = set()
        dev_re = re.compile(r"\b(vmc-\d+|ac-\d+|cv-\d+)\b")
        for p in _HERE.glob("**/FM-*.md"):
            meta = self._fm(p)
            applies = meta.get("applies_to", []) or []
            tags = " ".join(str(t) for t in meta.get("tags", []) or [])
            metric_hint = []
            low = tags.lower()
            if "振动" in low or "vibration" in low:
                metric_hint.append("vibration_mm_s")
            if "温度" in low or "heat" in low:
                metric_hint.append("temperature_c")
            if "电流" in low or "current" in low:
                metric_hint.append("current_a")
            for dev in applies:
                for met in metric_hint or ["*"]:
                    covered.add(f"{dev}/{met}")
                    covered.add(f"{dev}/*")
        return covered

    # ---------- CLI ----------
    def run(self, output: str | Path = _OUTPUT_DIR / "maintenance-todos.yaml") -> dict:
        todos = self.inspect()
        _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output = Path(output)
        output.write_text(
            "# 维护 Agent 巡检待办（自动生成，需人工确认后走 ingest()）\n"
            + yaml.safe_dump(todos, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
        print(f"维护 Agent 巡检完成 → {output}")
        print(f"  热知识 {len(todos['hot_cards'])} / 错误 {len(todos['error_cards'])} "
              f"/ 过期 {len(todos['expired_cards'])} / 缺口 {len(todos['gap_cards'])}")
        return todos


if __name__ == "__main__":
    import sys
    ma = MaintenanceAgent()
    if len(sys.argv) > 1 and sys.argv[1] == "--plan":
        # 新行业资料规划（K5 钩子）
        plan = ma.plan_materials(_HERE / "scene-pack-spec.md")
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        ma.run()

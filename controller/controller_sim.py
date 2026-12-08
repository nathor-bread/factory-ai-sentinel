"""模拟控制器通道（S2 软模拟）：把"控制器会报什么码"软模拟出来，与哨兵事件对账。

设计动机
--------
FANUC / 空压机控制器读报警码需要 FOCAS / OPC UA 真通道（M2 真硬件）。
Demo 阶段不接真控制器，而是**用同一份 sensor 数据 + 控制器阈值表**，
模拟"如果控制器在读，它会在何时报哪个码"，与 detector 的事件对账。

对账逻辑
--------
1. 轮询 factory.db（与 detector 同源，确定性）
2. 按 (device_id, metric) 查 config/equipment.yaml 的 thresholds 中
   与 controller_alarm 关联的报警基础（basis）
3. 当 metric 值越过"控制器报警线"（critical 而非 warning）持续 N 秒时，
   生成一条 controller_alarm 事件写 controller.db
4. 对账：同一 (device_id, ts) 在 detector.events 里有、在 controller.alarms 里没有
   → 哨兵"提前发现"（情况②）；反之控制器报了而哨兵没报 → 哨兵漏报（需复盘）

与 detector 的边界
------------------
- detector 走 warning + critical + L2/L3 基线（哨兵视角）
- controller_sim 只走 critical（控制器视角），且带"持续 N 秒"门槛
- 两者共用同一 factory.db 读数，对账差异就是"哨兵增量价值"的量化证据

用法:
    python controller/controller_sim.py [--db data/controller.db] [--source-db data/factory.db]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "equipment.yaml"
KNOWLEDGE_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "equipment" / "REF-ALARM-01-报警代码参考表.md"


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def extract_alarm_codes(kb_md: Path) -> dict:
    """从 REF-ALARM-01 抽出 (设备, 指标) -> 控制器报警码映射。

    只解析"与哨兵 mapping 表"里明确写的对应关系，不做泛化。
    当前项目只有：
      - vmc-001/002/003 temperature_c -> ALM1074（FANUC 主轴过热）
      - ac-001 temperature_c -> E04（开山 排温）
    """
    text = kb_md.read_text(encoding="utf-8")
    mapping: dict[str, dict] = {}
    # 模式 1：FANUC 主轴
    if re.search(r"ALM1074", text):
        for did in ("vmc-001", "vmc-002", "vmc-003"):
            mapping.setdefault(did, {})["temperature_c"] = {
                "code": "ALM1074",
                "trigger": "电机温度>100°C AND 转速>19500rpm AND 持续30s",
                "note": "VMC850 最高 8000rpm，该报警对本机永远不触发（冗余设计）",
            }
    # 模式 2：空压机 E04
    if re.search(r"E04", text):
        mapping.setdefault("ac-001", {})["temperature_c"] = {
            "code": "E04",
            "trigger": "排气温度>105°C（开山 22kW 行业典型值）",
            "note": "开山具体 E 码待核实（C 级，交付以铭牌替换）",
        }
    return mapping


class AlarmSimulator:
    """按控制器视角模拟报警码事件。"""

    def __init__(self, db_path: Path, cfg: dict, mapping: dict):
        self.db_path = db_path
        self.cfg = cfg
        self.mapping = mapping
        self.thresholds = cfg["thresholds"]
        # 控制器持续门槛（秒）：FANUC D146=30s、空压机行业 2min
        self.sustain_seconds = 30
        self._sustain: dict[tuple[str, str], int] = {}  # (dev, metric) -> 已越线秒数

        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=DELETE;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS controller_alarms (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id   TEXT NOT NULL,
                ts          TEXT NOT NULL,
                metric      TEXT NOT NULL,
                code        TEXT NOT NULL,
                value       REAL NOT NULL,
                trigger     TEXT,
                note        TEXT,
                source      TEXT DEFAULT 'simulated',   -- 'simulated' 软模拟 / 'focas' 真通道
                UNIQUE (device_id, ts, metric, code)
            );
            CREATE INDEX IF NOT EXISTS idx_ctrl_ts ON controller_alarms (ts);
            CREATE INDEX IF NOT EXISTS idx_ctrl_code ON controller_alarms (code);
            """
        )
        self.conn.commit()
        self.count = 0

    def add(self, device_id: str, ts: str, metric: str, value: float,
            code: str, trigger: str, note: str) -> None:
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO controller_alarms
               (device_id, ts, metric, code, value, trigger, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (device_id, ts, metric, code, value, trigger, note),
        )
        if cur.rowcount:
            self.conn.commit()
            self.count += 1
            print(f"[controller_sim] {code} {device_id} {metric}={value:.2f} @ {ts}",
                  flush=True)

    def on_reading(self, payload: dict) -> None:
        """对一条读数，判断是否触发控制器报警码。"""
        dev = payload["device_id"]
        ts = payload["ts"]
        devmap = self.mapping.get(dev, {})
        for metric, spec in devmap.items():
            value = payload.get(metric)
            if value is None:
                continue
            # 控制器报警线 = thresholds 中该 basis 的 critical
            basis_key = _find_basis_for_metric(self.cfg, dev, metric)
            if not basis_key:
                continue
            crit = self.thresholds[basis_key]["critical"]
            key = (dev, metric)
            if value >= crit:
                self._sustain[key] = self._sustain.get(key, 0) + 1
                if self._sustain[key] >= self.sustain_seconds:
                    self.add(dev, ts, metric, value,
                             spec["code"], spec["trigger"], spec["note"])
                    self._sustain[key] = 0  # 报过即重置，避免重复刷
            else:
                self._sustain[key] = 0


def _find_basis_for_metric(cfg: dict, device_id: str, metric: str) -> str | None:
    """从 cfg 的 devices[].monitoring.points 查该 (dev, metric) 的 alarm_basis 名。"""
    for dev in cfg["devices"]:
        count = dev.get("count_in_cell", 1)
        ids = ([dev["id"]] if count == 1
               else [f"{dev['id'].rsplit('-', 1)[0]}-{i:03d}" for i in range(1, count + 1)])
        if device_id not in ids:
            continue
        for p in dev["monitoring"]["points"]:
            if p["metric"] == metric:
                return p["alarm_basis"]
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="模拟控制器通道：按控制器视角生成报警码事件")
    parser.add_argument("--db", default="data/controller.db", help="控制器事件库")
    parser.add_argument("--source-db", default="data/factory.db", help="数据源（consumer 写入）")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="轮询间隔秒")
    parser.add_argument("--sustain", type=int, default=5,
                        help="控制器持续越线秒数（默认 5；FANUC D146=30s，"
                             "Demo 阶段缩短到 5s 便于演示；真通道按 30s）")
    parser.add_argument("--once", action="store_true", help="处理完即退出")
    args = parser.parse_args()

    cfg = load_config()
    mapping = extract_alarm_codes(KNOWLEDGE_PATH)
    sim = AlarmSimulator(Path(args.db), cfg, mapping)
    sim.sustain_seconds = args.sustain

    print(f"[controller_sim] 映射: {json.dumps({k: list(v.values()) for k, v in mapping.items()}, ensure_ascii=False)}",
          flush=True)
    print(f"[controller_sim] 持续门槛: {sim.sustain_seconds}s（FANUC D146 / 空压机行业）", flush=True)

    src = sqlite3.connect(f"file:{args.source_db}?mode=ro", uri=True)
    # 游标
    sim.conn.execute("CREATE TABLE IF NOT EXISTS source_cursor (key TEXT PRIMARY KEY, last_id INTEGER)")
    sim.conn.commit()
    cur = sim.conn.execute("SELECT last_id FROM source_cursor WHERE key='controller'").fetchone()
    last_id = cur[0] if cur else 0

    print(f"[controller_sim] 数据源: {args.source_db}（游标 last_id={last_id}）", flush=True)
    try:
        while True:
            rows = src.execute(
                "SELECT id, device_id, ts, temperature_c, vibration_mm_s, current_a "
                "FROM readings WHERE id > ? ORDER BY id",
                (last_id,),
            ).fetchall()
            for row in rows:
                rid, did, ts, temp, vib, cur_a = row
                payload = {
                    "device_id": did, "ts": ts,
                    "temperature_c": temp, "vibration_mm_s": vib, "current_a": cur_a,
                }
                sim.on_reading(payload)
                last_id = rid
            if rows:
                sim.conn.execute(
                    "INSERT INTO source_cursor(key,last_id) VALUES('controller',?) "
                    "ON CONFLICT(key) DO UPDATE SET last_id=excluded.last_id", (last_id,))
                sim.conn.commit()
                if args.once:
                    break
            else:
                time.sleep(args.poll_interval)
    except KeyboardInterrupt:
        print("\n[controller_sim] 收到退出信号", flush=True)
    finally:
        src.close()
        sim.conn.close()


if __name__ == "__main__":
    main()

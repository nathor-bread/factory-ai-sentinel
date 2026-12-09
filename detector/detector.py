"""独立异常检测服务 v2.0（M0 演练 D6 升级版）。

v2.0 变更：
1. **阈值全部从 config/equipment.yaml 读取**，代码无硬编码，每条阈值可溯源
2. **三级检测**：L1 绝对阈值 / L2 自身历史基线 / L3 同类设备横向对比
3. **L2 去抖**：连续 N 点越界才报警（L1 不去抖，超红线立即报）
4. **事件表扩展**：新增 diagnosis / action / confirmed 字段，支持人工回填（经验沉淀闭环）
5. **事件快照**：异常发生时保存前后数据片段，供复盘与案例库

三条设计纪律（不变）：
- 数据泄漏纪律：绝不读取消息中的 anomaly 字段做判定，它只是事后评估的标准答案
- 基线防污染：被判异常的样本不进基线窗口，防止"习得异常为正常"
- 冷启动保护：样本不足时 L2 弃权，不硬猜

运行：
    python detector/detector.py [--db data/detector.db]
"""

import argparse
import json
import sqlite3
import statistics
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt
import yaml

from snapshot import SnapshotBuilder, SnapshotConfig, SnapshotStore

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "equipment.yaml"
TOPIC_FILTER = "factory/devices/+/telemetry"
METRICS = ("temperature_c", "vibration_mm_s", "current_a", "axial_vibration_mm_s")


# ============================================================
# 配置加载：把 YAML 转成检测器需要的运行时结构
# ============================================================

class Thresholds:
    """阈值解析器：把 (设备, 指标) 映射到具体的预警/停机线。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.raw = cfg["thresholds"]
        # (device_id, metric) -> alarm_basis 名称
        self.basis_map = {}
        # device_id -> rated_current
        self.rated = {}
        for dev in cfg["devices"]:
            count = dev.get("count_in_cell", 1)
            ids = ([dev["id"]] if count == 1
                   else [f"{dev['id'].rsplit('-', 1)[0]}-{i:03d}" for i in range(1, count + 1)])
            for did in ids:
                for p in dev["monitoring"]["points"]:
                    self.basis_map[(did, p["metric"])] = p["alarm_basis"]
                # 额定电流：优先显式配置
                rc = dev["specs"].get("rated_current_a")
                if rc:
                    self.rated[did] = float(rc)
                else:
                    kw = (dev["specs"].get("spindle_power_kw")
                          or dev["specs"].get("motor_power_kw", 0))
                    self.rated[did] = round(
                        kw * 1000 / (1.732 * 380 * 0.86 * 0.92), 1) if kw else 0.0

    def limits(self, device_id: str, metric: str):
        """返回 (预警线, 停机线, 依据名)。

        预警线可能为 inf —— 表示该指标不启用 L1 预警，早期发现完全交给 L2 基线。
        这是刻意设计：绝对阈值只做"硬红线保护"，灵敏度由相对基线负责。
        """
        basis = self.basis_map.get((device_id, metric))
        if not basis:
            return (float("inf"), float("inf"), "无依据")

        spec = self.raw[basis]
        if basis == "rated_current_ratio":
            rated = self.rated.get(device_id, 0)
            if rated <= 0:
                return (float("inf"), float("inf"), basis)
            return (rated * spec["warning"], rated * spec["critical"], basis)

        # YAML 的 .inf 解析为 float('inf')，直接透传即可
        return (float(spec["warning"]), float(spec["critical"]), basis)


# ============================================================
# 三级检测器
# ============================================================

class Detector:
    def __init__(self, writer: "EventWriter", cfg: dict, snapshot_on: bool = True):
        self.writer = writer
        self.cfg = cfg
        self.th = Thresholds(cfg)

        # 事件快照：异常时保存前后上下文，供复盘与 AI 解读
        # 与 writer 共用同一个 db 文件（不同表），保持"检测产物"集中
        self.snap = None
        if snapshot_on:
            snap_cfg = cfg.get("snapshot", {})
            self.snap = SnapshotBuilder(
                SnapshotStore(writer.db_path),
                SnapshotConfig(
                    pre_seconds=snap_cfg.get("pre_seconds", 300),
                    post_seconds=snap_cfg.get("post_seconds", 120),
                    cooldown_seconds=snap_cfg.get("cooldown_seconds", 600),
                ),
            )

        l2 = cfg["detection"]["l2_baseline"]
        self.window_size = l2["window_size"]
        self.warmup = l2["warmup_min_samples"]
        self.z_th = l2["z_threshold"]

        deb = cfg["detection"]["l2_debounce"]
        self.debounce_n = deb["consecutive_hits"] if deb.get("enabled") else 1

        l3 = cfg["detection"]["l3_peer_comparison"]
        self.l3_enabled = l3.get("enabled", False)
        self.l3_group = l3.get("group", [])
        self.l3_metric = l3.get("metric", "vibration_mm_s")
        self.l3_ratio = l3.get("deviation_ratio", 1.4)

        self.baselines = {}      # (dev, metric) -> deque[float]
        self.streaks = {}        # (dev, metric) -> 连续越界计数
        self.recent = {}         # (dev, metric) -> deque[(ts, value)] 供快照
        self.SNAPSHOT_LEN = 60   # 快照保留最近 60 个点（1Hz 约 1 分钟）
        self.processed = 0

    # ---------- L2 基线 ----------
    def _zscore(self, dev: str, metric: str, value: float):
        win = self.baselines.get((dev, metric))
        if not win or len(win) < self.warmup:
            return None
        mean = statistics.fmean(win)
        std = statistics.pstdev(win)
        if std < 1e-9:
            return None
        return (value - mean) / std, mean, std

    def _observe(self, dev: str, metric: str, value: float, is_anomaly: bool):
        """异常样本不进基线（防污染）。"""
        if is_anomaly:
            return
        key = (dev, metric)
        win = self.baselines.setdefault(key, deque(maxlen=self.window_size))
        win.append(value)

    # ---------- L3 横向对比 ----------
    def _peer_check(self, ts: str, snapshot: dict) -> None:
        """组内横向对比：某台显著高于同组中位数即提示。"""
        if not self.l3_enabled or len(self.l3_group) < 3:
            return
        values = {d: snapshot[d] for d in self.l3_group
                  if d in snapshot and snapshot[d] is not None}
        if len(values) < 3:
            return
        median = statistics.median(values.values())
        if median <= 0:
            return
        for dev, val in values.items():
            ratio = val / median
            if ratio >= self.l3_ratio:
                self.writer.add(
                    device_id=dev, ts=ts, metric=self.l3_metric, rule="L3",
                    value=val, baseline=round(median, 3), z=None,
                    detail=f"组内中位数{median:.2f}，本机为{ratio:.2f}倍"
                )
                print(f"[detector] L3 横向 {dev} {self.l3_metric}={val:.2f} "
                      f"(中位数{median:.2f}, {ratio:.2f}倍)", flush=True)

    # ---------- 主判定 ----------
    def on_reading(self, payload: dict) -> None:
        dev = payload["device_id"]
        ts = payload["ts"]
        is_anomaly_reading = False

        for metric in METRICS:
            value = payload.get(metric)
            if value is None:
                continue

            # 记录最近值供 L3 快照（同一时间戳的一组读数）
            self.recent.setdefault((dev, metric), deque(maxlen=self.SNAPSHOT_LEN)).append((ts, value))

            # 喂给事件快照的环形缓冲（高频，只做 append）
            if self.snap is not None:
                self.snap.observe(dev, metric, ts, value)

            warn, crit, basis = self.th.limits(dev, metric)

            # ---- L1 绝对阈值：不去抖，超线即报 ----
            hit_l1 = value >= warn
            level_l1 = "critical" if value >= crit else ("warning" if hit_l1 else None)
            if hit_l1:
                self.writer.add(
                    device_id=dev, ts=ts, metric=metric, rule="L1",
                    value=value, baseline=None, z=None,
                    detail=f"{basis} 预警线{warn:.2f}/停机线{crit:.2f}",
                    level=level_l1
                )
                is_anomaly_reading = True
                print(f"[detector] L1 {dev} {metric}={value:.2f} ≥ {warn:.2f}({basis}) [{level_l1}]",
                      flush=True)
                # 首次触发时生成快照（冷却期内不重复）
                if self.snap is not None and self.snap.should_trigger(dev, metric, ts):
                    s = self.snap.build(dev, metric, ts, "L1")
                    if s:
                        print(f"[detector] 📸 快照: {s[:100]}", flush=True)

            # ---- L2 统计基线：连续N点越界才报 ----
            zs = self._zscore(dev, metric, value)
            hit_l2_now = zs is not None and abs(zs[0]) > self.z_th

            key = (dev, metric)
            if hit_l2_now:
                self.streaks[key] = self.streaks.get(key, 0) + 1
            else:
                self.streaks[key] = 0

            hit_l2 = hit_l2_now and self.streaks[key] >= self.debounce_n
            if hit_l2:
                self.writer.add(
                    device_id=dev, ts=ts, metric=metric, rule="L2",
                    value=value, baseline=round(zs[1], 2), z=round(zs[0], 1),
                    detail=f"基线{zs[1]:.2f}±{zs[2]:.2f}, 偏离{zs[0]:+.1f}σ, 连续{self.streaks[key]}点",
                    level="warning"
                )
                is_anomaly_reading = True
                print(f"[detector] L2 {dev} {metric}={value:.2f} z={zs[0]:+.1f} "
                      f"(连续{self.streaks[key]}点)", flush=True)
                # L2 首次触发也生成快照（早期异常最有复盘价值）
                if self.snap is not None and self.snap.should_trigger(dev, metric, ts):
                    s = self.snap.build(dev, metric, ts, "L2")
                    if s:
                        print(f"[detector] 📸 快照: {s[:100]}", flush=True)

            self._observe(dev, metric, value, is_anomaly_reading)

        # ---- L3 横向对比（基于本轮同组设备的振动值）----
        if self.l3_metric in payload or any(
                d == dev for d in self.l3_group):
            snapshot = {}
            for d in self.l3_group:
                r = self.recent.get((d, self.l3_metric))
                if r and r[-1][0] == ts:
                    snapshot[d] = r[-1][1]
            if len(snapshot) >= 3:
                self._peer_check(ts, snapshot)

        self.processed += 1
        if self.processed % 300 == 0:
            print(f"[detector] 已判读 {self.processed} 个指标点 / 事件累计 {self.writer.count}",
                  flush=True)


# ============================================================
# 事件存储（支持人工回填）
# ============================================================

class EventWriter:
    def __init__(self, db_path: Path):
        self.db_path = db_path          # 供 SnapshotStore 共用同一 db 文件
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=DELETE;")   # 跨 9p 挂载安全
        self.conn.execute("PRAGMA busy_timeout=5000;")    # 锁等待 5s，避免 database is locked 立即失败
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id  TEXT NOT NULL,
                ts         TEXT NOT NULL,
                metric     TEXT NOT NULL,
                rule       TEXT NOT NULL,              -- L1 / L2 / L3
                level      TEXT,                       -- warning / critical
                value      REAL NOT NULL,
                baseline   REAL,                       -- L2/L3 记录参照值
                z          REAL,                       -- L2 偏离倍数
                detail     TEXT,                       -- 判定依据说明（可解释性）
                -- 以下为人工回填字段（经验沉淀闭环）
                diagnosis  TEXT,                       -- 实际原因
                action     TEXT,                       -- 处置措施
                confirmed  INTEGER DEFAULT 0,          -- 0未确认 1真实故障 -1误报
                filled_by  TEXT,
                filled_at  TEXT,
                UNIQUE (device_id, ts, metric, rule)
            )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_rule ON events (rule);")
        self.conn.commit()
        self.count = 0

    def add(self, device_id, ts, metric, rule, value, baseline=None,
            z=None, detail=None, level=None) -> None:
        with self.lock:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO events
                   (device_id, ts, metric, rule, level, value, baseline, z, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (device_id, ts, metric, rule, level, value, baseline, z, detail),
            )
            if cur.rowcount:
                self.conn.commit()
                self.count += 1

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def _cleanup_orphans(wconn) -> int:
    """清理 ai_interpretations 里的孤儿记录，返回清理条数。

    ### 背景
    events 表在重新播种（factory.db 重建后重跑仿真）时，event_id 会整体位移。
    旧 id 对应的解读留在 ai_interpretations 里就成了"孤儿"——event_id 在 events
    表中已不存在，但 Grafana 面板直接查这张表，会显示指向幽灵事件的脏数据。

    ### 处理规则（按 ts + device_id + metric 三元组映射到新 id）
      - 新 id 存在且尚无解读 → 改写 event_id（保留已付出的 LLM 调用）
      - 新 id 已有解读       → 删除孤儿（同一物理事件的重复解读）
      - 映射不到            → 删除（物理事件已不存在）

    失败不抛出：清理是辅助动作，不能影响检测主流程。
    """
    try:
        rows = wconn.execute("""
            SELECT ai.event_id, ai.ts, ai.device_id, ai.metric
            FROM ai_interpretations ai
            LEFT JOIN events e ON e.id = ai.event_id
            WHERE e.id IS NULL
        """).fetchall()
        if not rows:
            return 0

        remap: list[tuple] = []
        drop: list[tuple] = []
        for old_id, ts, dev, metric in rows:
            cands = wconn.execute(
                "SELECT id FROM events WHERE ts=? AND device_id=? AND metric=?",
                (ts, dev, metric),
            ).fetchall()
            if len(cands) != 1:
                drop.append((old_id,))
                continue
            new_id = cands[0][0]
            has = wconn.execute(
                "SELECT 1 FROM ai_interpretations WHERE event_id=?", (new_id,)
            ).fetchone()
            if has:
                drop.append((old_id,))
            else:
                remap.append((new_id, old_id))

        for new_id, old_id in remap:
            wconn.execute(
                "UPDATE ai_interpretations SET event_id=? WHERE event_id=?",
                (new_id, old_id))
        if drop:
            wconn.executemany(
                "DELETE FROM ai_interpretations WHERE event_id=?", drop)
        wconn.commit()
        print(f"[detector] 🧹 清理孤儿解读 {len(rows)} 条"
              f"（改写 {len(remap)}，删除 {len(drop)}）", flush=True)
        return len(rows)
    except Exception as e:
        print(f"[detector] ⚠ 孤儿清理失败（不影响检测）: {e}", flush=True)
        return 0


def _auto_explain_unread(wconn, db_path: str, cfg: dict, model_cfg: dict,
                         factory_db, batch: int = 20, limit: int = 0,
                         workers: int = 4, enable_thinking: bool | None = False,
                         thinking_budget: int | None = None) -> None:
    """常驻模式：给"尚未解读"的事件批量做 AI 解读并落库。

    - 挑 events 里 event_id 尚未出现在 ai_interpretations 的事件（按 id 升序）
    - 复用 ai_explain.explain + persist_interpretation，幂等（同 event_id 重复跑则更新）
    - 失败不抛出（调用方已 try/except），不影响检测主流程
    - 与旧版 _auto_explain_latest（只挑最新 1 条）的区别：
      新版把历史所有未解读事件都补上，Grafana"全量 AI 解读"面板就能看到完整原因/后果/方案
    - batch: 每轮最多处理多少条（默认 20，避免一次刷太多 LLM 调用）
      limit: 0=处理所有未解读（用于 --once 离线重放），>0=每轮最多 limit 条

    ### 并发与 thinking（2026-12-09）
    单条解读耗时的主因是模型的"深度思考"（reasoning）token，而非本地计算。
      - enable_thinking=False：关思考，实测 56s → 8s/条
      - workers=4：4 路并发，ModelScope 免费额度下稳定（8 路会触发 429 限流）
    **落库刻意保持串行**：LLM 调用是网络 IO，SQLite 写入是文件 IO，
    并发写会撞 "database is locked"。所以线程池只做解读，主线程顺序落库。
    """
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "ai_explain", str(Path(__file__).resolve().parent / "ai_explain.py"))
    ai = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ai)

    # 自愈：events 表被重新播种后，旧 event_id 的解读会变成孤儿，
    # 在 Grafana 面板里显示成"指向不存在事件"的脏数据。
    # 这里每次开跑前顺手清一次（幂等、无孤儿时零开销）。
    _cleanup_orphans(wconn)

    # 幂等建表：detector.db 清库重跑后 ai_interpretations 可能不存在，
    # 先建表再做"未解读"查询，避免 no such table 错误
    wconn.execute("""CREATE TABLE IF NOT EXISTS ai_interpretations (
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
    wconn.commit()

    # 找尚未解读的事件（按 id 升序）
    # limit=0 表示"全部"（--once 离线重放模式），取所有未解读；
    # limit>0 表示"每轮最多 limit 条"（常驻模式分批补全）
    fetch_n = limit if limit > 0 else 10**9
    rows = wconn.execute(
        """SELECT id, ts, device_id, metric, value, rule FROM events
           WHERE id NOT IN (SELECT event_id FROM ai_interpretations)
           ORDER BY id ASC LIMIT ?""", (fetch_n,)).fetchall()
    if not rows:
        return
    print(f"[detector] 🤖 批量AI解读 {len(rows)} 条未解读事件（batch={batch}, limit={limit or '全部'}，"
          f"并发={workers}）", flush=True)

    def _one(row):
        """解读单条。纯网络 IO，放线程池里跑；不碰数据库。"""
        ev = dict(zip(("id", "ts", "device_id", "metric", "value", "rule"), row))
        # 余额耗尽后直接短路，避免继续发无效请求
        if ai._RATE_LIMITER.is_exhausted:
            return ev, {"error": "账户余额耗尽，已跳过"}
        snap = ai.load_snapshot_for(Path(db_path), ev["device_id"], ev["metric"])
        try:
            result = ai.explain(ev, snap, cfg, model_cfg, factory_db,
                                enable_thinking=enable_thinking,
                                thinking_budget=thinking_budget)
        except Exception as e:
            result = {"error": f"{type(e).__name__}: {e}"}
        return ev, result

    def _persist_one(ev, result):
        """主线程串行落库：避免并发写 SQLite 撞锁。"""
        if "error" in result or result.get("parse_error"):
            err = result.get("error") or result.get("raw", "")[:120]
            # 余额耗尽是全局性终态，刷屏无意义，只提示一次
            if "余额耗尽" not in err:
                print(f"[detector] ⚠ AI解读失败 #{ev['id']} {err}", flush=True)
            return  # 解读失败不入库，留给下一轮重试
        ai.persist_interpretation(Path(db_path), ev, result)
        print(f"[detector] 🤖 自动AI解读 #{ev['id']} {ev['device_id']} {ev['metric']} "
              f"→ {result.get('severity')} / {result.get('sop_ref')}", flush=True)

    # 并发解读（网络 IO）。用 submit + as_completed 增量消费：
    # 每完成一条就立刻落库，进程被中断也不会丢掉已解读的结果。
    if workers > 1 and len(rows) > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_one, row): row for row in rows}
            for fut in as_completed(futures):
                ev, result = fut.result()
                _persist_one(ev, result)
    else:
        for row in rows:
            ev, result = _one(row)
            _persist_one(ev, result)


def main() -> None:
    parser = argparse.ArgumentParser(description="三级异常检测服务 v2.1（数据源: factory.db 增量轮询）")
    parser.add_argument("--db", default="data/detector.db", help="检测器事件库 detector.db")
    parser.add_argument("--source-db", default="data/factory.db", help="数据源库 factory.db（consumer 写入）")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--poll-interval", type=float, default=2.0,
                        help="轮询间隔秒数（默认2s；演示可设小些更快追上）")
    parser.add_argument("--once", action="store_true",
                        help="处理完当前 factory.db 已有数据即退出（用于离线重放/验收）")
    parser.add_argument("--reset-cursor", action="store_true",
                        help="从 factory.db 第 0 条重新处理（清库后重放用）")
    parser.add_argument("--no-ai", action="store_true",
                        help="常驻模式下不自动做 AI 解读落库（默认：新事件自动解读并写 ai_interpretations）")
    parser.add_argument("--ai-model", type=int, default=0,
                        help="models.json 中模型索引（默认0=Agnes；1/2=Qwen 需 ModelScope 余额）")
    parser.add_argument("--ai-workers", type=int, default=2,
                        help="AI 解读并发路数（默认2；免费额度并发再高会被限流拒绝）")
    parser.add_argument("--ai-qpm", type=int, default=4,
                        help="AI 解读限速：每分钟最多请求数（Agnes 免费额度实测约2QPM）")
    parser.add_argument("--ai-burst", type=int, default=3,
                        help="令牌桶突发容量（Agnes 允许短时突发）")
    parser.add_argument("--ai-no-thinking", action="store_true",
                        help="关闭模型深度思考：单条 56s → 8s，实测 JSON 质量无下降")
    args = parser.parse_args()

    cfg = yaml.safe_load(open(args.config, encoding="utf-8"))
    writer = EventWriter(Path(args.db))
    detector = Detector(writer, cfg)

    # ---- 自动 AI 解读（常驻 + 离线重放）：新事件自动解读并落库，供 Grafana「AI 解读」面板 ----
    # v2.2 改动：--once 模式也做全量补解读（limit=0），不再只常驻才跑
    ai_enabled = not args.no_ai
    ai_model_cfg = None
    ai_factory_db = Path(args.source_db)
    # 设置全局限速（免费额度按 QPM/突发窗口限流，与并发数无关）
    try:
        from rate_limit import RATE_LIMITER
        RATE_LIMITER.configure(args.ai_qpm, args.ai_burst)
    except Exception:
        pass
    if ai_enabled:
        import json as _json
        from pathlib import Path as _P
        _models_json = _P.home() / ".workbuddy" / "models.json"
        if _models_json.exists():
            _models = _json.load(open(_models_json, encoding="utf-8"))
            _idx = args.ai_model
            if _idx < 0 or _idx >= len(_models):
                print(f"[detector] ⚠ --ai-model 索引 {_idx} 越界（共 {len(_models)} 个），回退索引 0", flush=True)
                _idx = 0
            ai_model_cfg = _models[_idx]
            # model_scope 等端点 url 可能缺 /chat/completions 后缀，自动补全
            if not ai_model_cfg["url"].rstrip("/").endswith("chat/completions"):
                ai_model_cfg["url"] = ai_model_cfg["url"].rstrip("/") + "/chat/completions"
            print(f"[detector] 自动AI解读已启用（模型 {ai_model_cfg.get('id')}，索引{_idx}，url={ai_model_cfg['url']}）", flush=True)
        else:
            print("[detector] ⚠ 未找到 models.json，自动AI解读关闭", flush=True)
            ai_enabled = False

    l2 = cfg["detection"]["l2_baseline"]
    l3 = cfg["detection"]["l3_peer_comparison"]
    print(f"[detector] 配置加载：L2窗口{l2['window_size']} 阈值{l2['z_threshold']}σ "
          f"去抖{detector.debounce_n}点 | L3组{len(l3['group'])}台 倍数{l3['ratio'] if 'ratio' in l3 else l3['deviation_ratio']}",
          flush=True)

    # ---- 数据源：从 factory.db 增量轮询（替代 MQTT 实时订阅）----
    # 设计动机：MQTT 实时消费时序不可控（detector 连接时之前发布的数据丢失），
    # 而 consumer 已把全量有序数据写进 factory.db，detector 从 db 读既确定性、可重放，
    # 又贴近"设备数据落库后离线检测"的生产形态。判定逻辑（L1/L2/L3）不变。
    import time
    src = sqlite3.connect(f"file:{args.source_db}?mode=ro", uri=True)
    # 游标：记录已处理到的最大 id
    # （游标存 detector.db 的 meta 表，重启不重复处理）
    writer.conn.execute("""CREATE TABLE IF NOT EXISTS source_cursor (
        key TEXT PRIMARY KEY, last_id INTEGER)""")
    writer.conn.commit()
    if args.reset_cursor:
        writer.conn.execute("DELETE FROM source_cursor")
        writer.conn.commit()
    cur = writer.conn.execute("SELECT last_id FROM source_cursor WHERE key='factory'").fetchone()
    last_id = cur[0] if cur else 0

    print(f"[detector] 数据源: {args.source_db}（增量轮询，游标 last_id={last_id}，间隔{args.poll_interval}s）",
          flush=True)

    # 检测 factory.db 是否有 axial_vibration_mm_s 列（v2.2 软模拟轴向测点）
    cols = [r[1] for r in src.execute("PRAGMA table_info(readings)").fetchall()]
    has_axial = "axial_vibration_mm_s" in cols
    if not has_axial:
        print("[detector] ⚠ factory.db 无 axial_vibration_mm_s 列，轴向指标跳过", flush=True)

    try:
        while True:
            rows = src.execute(
                "SELECT id, device_id, ts, temperature_c, vibration_mm_s, current_a"
                + (", axial_vibration_mm_s" if has_axial else " AS axial_vibration_mm_s")
                + " FROM readings WHERE id > ? ORDER BY id",
                (last_id,)).fetchall()
            for row in rows:
                rid, did, ts, temp, vib, cur_a = row[:6]
                axial = row[6] if len(row) > 6 and has_axial else None
                payload = {
                    "device_id": did, "ts": ts,
                    "temperature_c": temp, "vibration_mm_s": vib, "current_a": cur_a,
                    "axial_vibration_mm_s": axial,
                }
                detector.on_reading(payload)
                last_id = rid
            if rows:
                writer.conn.execute(
                    "INSERT INTO source_cursor(key,last_id) VALUES('factory',?) "
                    "ON CONFLICT(key) DO UPDATE SET last_id=excluded.last_id", (last_id,))
                writer.conn.commit()

                # ---- 常驻模式：新数据进来后，给"尚未解读的最新事件"自动做 AI 解读落库 ----
                if ai_enabled and ai_model_cfg is not None:
                    try:
                        _auto_explain_unread(writer.conn, args.db, cfg, ai_model_cfg,
                                               ai_factory_db,
                                               batch=20,
                                               limit=0 if args.once else 20,
                                               workers=args.ai_workers,
                                               enable_thinking=False if args.ai_no_thinking else None)
                    except Exception as _e:
                        print(f"[detector] ⚠ 自动AI解读失败（不影响检测）: {_e}", flush=True)

            if args.once:
                # 离线重放：处理完已有数据即退出
                break

            # 实时轮询模式：短暂等待后继续（让 consumer 有时间写新数据）
            time.sleep(args.poll_interval)
    except KeyboardInterrupt:
        print("[detector] 收到退出信号", flush=True)
    finally:
        src.close()
        writer.close()


if __name__ == "__main__":
    sys.exit(main())
"""事件快照：为异常事件保存前后数据上下文，供复盘与 AI 解读使用。

## 为什么需要快照

检测器输出的单条事件长这样：
    vmc-001 振动 3.85mm/s 基线1.88 偏离+7.0σ

但人要判断、AI 要解释，需要知道更多：
- 异常是**突然跳上去**还是**缓慢爬升**？（趋势）
- 异常期间**其他指标**有没有一起动？（协同性 → 区分故障类型）
- 异常**持续多久**？现在恢复了没有？
- 异常前后的**正常水平**是多少？（基线可信度）

这些信息无法从单点获得，必须在异常发生时把上下文"快照"下来。

## 设计决策

1. **快照窗口**：异常点前 5 分钟 + 后 2 分钟（1Hz 约 300 + 120 条）
   - 前 5 分钟足以看出趋势形态
   - 后 2 分钟足以看出是否自恢复
   - 为什么不更长：数据量会爆炸（每事件 420 条 × 3 指标）

2. **触发时机**：检测器首次对某 (设备, 指标) 报警时触发一次
   - 用"冷却期"避免同一异常反复快照（默认 10 分钟内不重复）
   - 例：振动异常持续 5 分钟产生 300 条 L2 事件，只快照第一次

3. **存储**：单独表 events_snapshot，JSON 存储，避免污染事件表
   - 结构：{metric, points: [{ts, value}], stats: {...}}

4. **不侵入检测判定的实时性**：快照在独立线程异步生成，
   不阻塞 MQTT 回调（否则会拖慢判读速度）

## AI 解读的价值

有了快照，可以生成这样的提示词给 LLM：

    "设备 vmc-001 主轴振动在 15:52:00 开始从 1.9mm/s 爬升至 3.9mm/s，
    8 分钟内持续偏高，同期温度从 58℃轻微升至 61℃，电流基本不变。
    基线历史为 1.88±0.28。请根据知识库中的故障模式，分析最可能的原因
    与建议处置。"

没有快照，只能给对方一个孤立的 3.9mm/s —— 无从判断。
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SnapshotConfig:
    pre_seconds: int = 300      # 异常前多久
    post_seconds: int = 120     # 异常后多久
    cooldown_seconds: int = 600 # 同一(设备,指标)的快照冷却期


class SnapshotStore:
    """快照存储。单独表，JSON 字段。"""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS events_snapshot (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id   TEXT NOT NULL,
        metric      TEXT NOT NULL,
        trigger_ts  TEXT NOT NULL,       -- 触发快照的那个异常点时间
        rule        TEXT,                -- 触发规则 L1/L2/L3
        window_start TEXT,               -- 快照覆盖的时间范围
        window_end   TEXT,
        n_points    INTEGER,
        summary     TEXT,                -- 人类可读摘要（直接用于展示/AI提示词）
        payload     TEXT,                -- 完整数据点 JSON
        created_at  TEXT,
        UNIQUE (device_id, metric, trigger_ts)
    );
    CREATE INDEX IF NOT EXISTS idx_snap_ts ON events_snapshot (trigger_ts);
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=DELETE;")
        self.conn.execute("PRAGMA busy_timeout=5000;")    # 锁等待 5s
        self.conn.executescript(self.SCHEMA)
        self.conn.commit()

    def save(self, device_id: str, metric: str, trigger_ts: str, rule: str,
             points: list[tuple[str, float]], summary: str) -> None:
        payload = json.dumps(
            [{"ts": t, "v": v} for t, v in points], ensure_ascii=False
        )
        with self.lock:
            self.conn.execute(
                """INSERT OR IGNORE INTO events_snapshot
                   (device_id, metric, trigger_ts, rule, window_start, window_end,
                    n_points, summary, payload, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
                (device_id, metric, trigger_ts, rule,
                 points[0][0] if points else None,
                 points[-1][0] if points else None,
                 len(points), summary, payload),
            )
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()


class SnapshotBuilder:
    """快照生成器：维护环形缓冲，异常时取上下文。

    线程安全说明：
    - observe() 在 MQTT 回调线程调用（高频，只做 append）
    - build() 在独立线程调用（低频，做统计与写库）
    - 缓冲区用 deque(maxlen)，append 是原子的，读取时复制一份快照
    """

    def __init__(self, store: SnapshotStore, cfg: SnapshotConfig | None = None):
        from collections import deque
        self.store = store
        self.cfg = cfg or SnapshotConfig()
        # (device, metric) -> deque[(ts, value)]，容量 = 前窗口 + 后窗口 + 余量
        self.capacity = self.cfg.pre_seconds + self.cfg.post_seconds + 60
        self.buffers = {}
        self._deque = deque
        # 冷却记录：(device, metric) -> 上次快照时间戳（epoch 秒）
        self.last_snapshot = {}
        self.snapshot_count = 0

    def observe(self, device_id: str, metric: str, ts: str, value: float) -> None:
        """记录数据点（高频调用，只做 append）。"""
        key = (device_id, metric)
        buf = self.buffers.get(key)
        if buf is None:
            buf = self._deque(maxlen=self.capacity)
            self.buffers[key] = buf
        buf.append((ts, value))

    def should_trigger(self, device_id: str, metric: str, ts: str) -> bool:
        """判断是否该生成快照（冷却期内不重复）。"""
        key = (device_id, metric)
        now = time.time()
        last = self.last_snapshot.get(key, 0)
        if now - last < self.cfg.cooldown_seconds:
            return False
        self.last_snapshot[key] = now
        return True

    def build(self, device_id: str, metric: str, trigger_ts: str, rule: str) -> str:
        """生成快照并落库。返回人类可读摘要。"""
        key = (device_id, metric)
        buf = self.buffers.get(key)
        if not buf:
            return ""

        points = list(buf)  # 复制快照，避免并发修改
        values = [v for _, v in points]
        if not values:
            return ""

        # 统计分析：不能只看首尾均值，否则"突然跳升"会被平均掉
        n = len(values)

        # 基线段 = 前 2/3（异常通常发生在尾部），异常段 = 后 1/3
        # 这样"末段突然升高"不会被前段稀释
        split = max(1, int(n * 2 / 3))
        base_seg = values[:split]
        recent_seg = values[split:]

        v_now = points[-1][1]
        v_min, v_max = min(values), max(values)
        mean_base = statistics.fmean(base_seg)
        mean_recent = statistics.fmean(recent_seg) if recent_seg else v_now
        delta = mean_recent - mean_base
        delta_pct = (delta / mean_base * 100) if mean_base else 0

        # 趋势判定：同时看"末段均值偏移"和"当前值偏移"，取更显著的那个
        # 因为去抖要求连续N点，触发时前几个异常点可能还在 recent_seg 里被平均
        cur_delta_pct = ((v_now - mean_base) / mean_base * 100) if mean_base else 0
        eff_delta_pct = max(abs(delta_pct), abs(cur_delta_pct), key=abs)
        direction = "上升" if (cur_delta_pct if abs(cur_delta_pct) >= abs(delta_pct)
                              else delta_pct) > 0 else "下降"

        if eff_delta_pct < 10:
            trend = "基本平稳"
        else:
            trend = f"{direction} {eff_delta_pct:.0f}%"

        # 形态判定：突变 vs 渐变（故障类型判断的关键线索）
        # 【判据两次修正记录】
        # v1: tail5/tail20 > 1.25 → 缓慢爬升时最后5点也自然高于前20点均值
        #     （实测 3.27 vs 2.1 = 1.56，误判为"突升"）
        # v2: 最大单步跳变 / 基线均值 > 30% → 正常噪声的单步跳变本身就够大
        #     （σ=0.25时偶发0.6的跳变 = 31%，仍误判）
        # v3(当前): 跳变必须**显著超过该序列自身的正常波动**才叫突变。
        #     用基线段（异常前）的标准差衡量：max_step > 4σ_base 才算突变。
        #     物理含义：突变故障的单次跃升会远超噪声幅度；渐变故障每步都淹没在噪声里。
        base_std = statistics.pstdev(base_seg) if len(base_seg) > 1 else 0
        steps = [values[i] - values[i - 1] for i in range(1, n) if i >= split]
        max_step = max((abs(s) for s in steps), default=0)
        step_sigmas = (max_step / base_std) if base_std > 1e-9 else 0

        if step_sigmas > 4.0:
            shape = "突升"
        elif eff_delta_pct > 10:
            shape = "渐升"
        elif eff_delta_pct < -10:
            shape = "下降"
        else:
            shape = "平稳"

        shape_detail = (f"最大单步 {max_step:.2f}（{step_sigmas:.1f}×基线噪声）"
                        if base_std > 1e-9 else "")

        # 波动性判定（间歇性故障的特征）
        std_all = statistics.pstdev(values)
        cv = (std_all / statistics.fmean(values) * 100) if statistics.fmean(values) else 0
        volatility = "波动大" if cv > 25 else ("波动中等" if cv > 12 else "波动小")

        summary = (
            f"{device_id} {metric}：{n} 点窗口，基线 {mean_base:.2f} → 当前 {v_now:.2f}"
            f"（{trend}，形态{shape}）；范围 {v_min:.2f}~{v_max:.2f}；"
            f"{volatility}（CV {cv:.0f}%）；规则 {rule}"
            + (f"；{shape_detail}" if shape_detail else "")
        )

        self.store.save(device_id, metric, trigger_ts, rule, points, summary)
        self.snapshot_count += 1
        return summary


def load_snapshot(db_path: Path, device_id: str = None, limit: int = 10):
    """读取快照，供查看或喂给 AI。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    if device_id:
        rows = conn.execute(
            """SELECT device_id, metric, trigger_ts, rule, n_points, summary, payload
               FROM events_snapshot WHERE device_id=? ORDER BY id DESC LIMIT ?""",
            (device_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT device_id, metric, trigger_ts, rule, n_points, summary, payload
               FROM events_snapshot ORDER BY id DESC LIMIT ?""", (limit,)
        ).fetchall()
    conn.close()
    return rows


if __name__ == "__main__":
    import argparse, sys
    parser = argparse.ArgumentParser(description="查看事件快照")
    parser.add_argument("--db", default="data/detector.db")
    parser.add_argument("--device", help="只看某台设备")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--show-payload", action="store_true", help="显示完整数据点")
    args = parser.parse_args()

    p = Path(args.db)
    if not p.exists():
        sys.exit(f"数据库不存在: {p}")

    rows = load_snapshot(p, args.device, args.limit)
    if not rows:
        sys.exit("没有快照记录（先在检测器里启用快照功能并触发异常）")

    for dev, metric, ts, rule, n, summary, payload in rows:
        print(f"\n[{ts[11:19]}] {dev} {metric} (规则{rule}, {n}点)")
        print(f"  {summary}")
        if args.show_payload:
            points = json.loads(payload)
            print(f"  数据点: {[round(x['v'],2) for x in points[:20]]}...")
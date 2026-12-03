"""独立异常检测服务（D6）。

设计要点：
1. 与 consumer 平行订阅同一 MQTT 主题，独立进程、独立数据库——检测层与存储层解耦
2. 两级检测：
   L1 规则阈值：来自设备铭牌/工艺经验的硬红线，完全可解释（客户追问时能答上来）
   L2 统计基线：滚动窗口均值 ± N·σ，每设备每指标自适应（"先学正常，偏离即异常"）
3. 数据泄漏纪律：本服务【只读取原始指标值】，绝不使用消息里模拟器自带的
   anomaly 字段做判定——该字段仅作为离线评估的"标准答案"（见 evaluate.py）。
   这是 ML 工程的第一红线（对应错误对照 Z02：训练/验证信息不得混入预测特征）。
4. 基线防污染：只有"未被判定为异常"的样本才进入滚动基线窗口，否则长时间异常
   会把基线本身拖高，检测器逐渐"习得异常为正常"而失明——工业现场真实会犯的错。
5. 冷启动保护：基线样本不足 WARMUP_MIN_SAMPLES 时 L2 不工作（新上线设备没有历史）。

运行：
    python detector/detector.py [--broker 127.0.0.1:1883] [--db data/detector.db]
"""

import argparse
import json
import sqlite3
import statistics
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt

TOPIC_FILTER = "factory/devices/+/telemetry"

# ---- L1 规则阈值（单位与 sensor 字段一致）----
# 📌 假设：数值来源于常见工业设备铭牌裕量。交付真实项目时应替换为客户
#    提供的设备说明书阈值——这一点要写进项目文档，不能拿假设当实测。
RULES = {
    "dev-001": {  # CNC机床主轴（正常 temp~62 vib~2.8 amp~15）
        "temperature_c": 90.0,
        "vibration_mm_s": 7.0,
        "current_a": 25.0,
    },
    "dev-002": {  # 空压机（正常 temp~78 vib~4.5 amp~22）
        "temperature_c": 95.0,
        "vibration_mm_s": 12.0,
        "current_a": 35.0,
    },
    "dev-003": {  # 传送带电机（正常 temp~55 vib~1.9 amp~8.5）
        "temperature_c": 80.0,
        "vibration_mm_s": 5.0,
        # 📌 电流阈值有意设为16.0：高于铭牌但留有裕量。模拟器overcurrent注入
        #    值为 8.5*1.8~+3 = 15.3~18.3，约一半落在阈值之下——L1 存在真实盲区，
        #    正好用数据证明"L1不够、L2来补"，而不是嘴上说说。
        "current_a": 16.0,
    },
}
METRICS = ("temperature_c", "vibration_mm_s", "current_a")

# ---- L2 基线参数 ----
WINDOW_SIZE = 120          # 滚动窗口：约2分钟（1条/秒）
WARMUP_MIN_SAMPLES = 40    # 冷启动：样本不足不启用L2
Z_THRESHOLD = 3.0          # 3σ判定线（统计惯例）


class Baseline:
    """每设备每指标一份滚动基线，只吸收正常样本。"""

    def __init__(self):
        self.windows = {}  # (device_id, metric) -> deque[float]

    def observe(self, device_id: str, metric: str, value: float, is_anomaly: bool) -> None:
        """异常样本不进基线，防止基线污染。"""
        if is_anomaly:
            return
        key = (device_id, metric)
        window = self.windows.setdefault(key, deque(maxlen=WINDOW_SIZE))
        window.append(value)

    def z_score(self, device_id: str, metric: str, value: float):
        """返回(z值, 均值)；样本不足或σ退化时返回None（L2弃权，不硬猜）。"""
        window = self.windows.get((device_id, metric))
        if not window or len(window) < WARMUP_MIN_SAMPLES:
            return None
        mean = statistics.fmean(window)
        std = statistics.pstdev(window)
        if std < 1e-9:  # 全同值退化
            return None
        return (value - mean) / std, mean


class EventWriter:
    """异常事件落库（与readings分库存放，检测层可独立重启而不影响存储层）。"""

    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # paho回调线程与主线程共用连接：显式放开线程限制并用锁串行写
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=DELETE;")  # 跨9p挂载安全（见排障笔记案例）
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                ts        TEXT NOT NULL,
                metric    TEXT NOT NULL,
                rule      TEXT NOT NULL,          -- L1 / L2
                value     REAL NOT NULL,
                baseline  REAL,                   -- L2记录均值便于事后解释；L1为NULL
                z         REAL,                   -- L2记录偏离倍数
                UNIQUE (device_id, ts, metric, rule)
            )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);")
        self.conn.commit()
        self.count = 0

    def add(self, device_id, ts, metric, rule, value, baseline, z) -> None:
        with self.lock:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO events
                   (device_id, ts, metric, rule, value, baseline, z)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (device_id, ts, metric, rule, value, baseline, z),
            )
            if cur.rowcount:
                self.conn.commit()  # 事件量远小于读数，逐条提交换取"告警不延迟"
                self.count += 1

    def close(self) -> None:
        with self.lock:
            self.conn.close()


class Detector:
    def __init__(self, writer: EventWriter):
        self.writer = writer
        self.baseline = Baseline()
        self.processed = 0

    def on_reading(self, payload: dict) -> None:
        """核心判定：先L1后L2，任一命中即异常。"""
        device_id = payload["device_id"]
        ts = payload["ts"]
        # ⚠️ 注意：payload里有 anomaly 字段（模拟器自首），本函数故意不读它。
        for metric in METRICS:
            value = payload.get(metric)
            if value is None:
                continue

            hit_l1 = value > RULES.get(device_id, {}).get(metric, float("inf"))

            zs = self.baseline.z_score(device_id, metric, value)
            hit_l2 = zs is not None and abs(zs[0]) > Z_THRESHOLD

            is_anomaly = hit_l1 or hit_l2

            if is_anomaly:
                # 双规则同时命中时两条事件都记（评估时能看清各层贡献）
                if hit_l1:
                    self.writer.add(device_id, ts, metric, "L1", value, None, None)
                if hit_l2:
                    self.writer.add(device_id, ts, metric, "L2", value, round(zs[1], 2), round(zs[0], 1))
                print(f"[detector] 异常 {device_id} {metric}={value} "
                      f"{'L1超阈值' if hit_l1 else ''}{'L2 z={:+.1f}'.format(zs[0]) if hit_l2 else ''}",
                      flush=True)

            # 基线只吸收正常样本
            self.baseline.observe(device_id, metric, value, is_anomaly)
            self.processed += 1
            if self.processed % 60 == 0:
                print(f"[detector] 已判读 {self.processed} 个指标点 / 事件累计 {self.writer.count}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="MQTT异常检测服务 (L1规则 + L2统计基线)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--db", default="data/detector.db")
    args = parser.parse_args()

    writer = EventWriter(Path(args.db))
    detector = Detector(writer)

    def on_connect(client, userdata, flags, reason_code, properties=None):
        print(f"[detector] 已连接broker: {reason_code}", flush=True)
        client.subscribe(TOPIC_FILTER, qos=1)

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            print(f"[detector] 丢弃坏消息: {exc}", flush=True)
            return
        detector.on_reading(payload)

    def on_disconnect(client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            print(f"[detector] ⚠️ 掉线 rc={reason_code}，paho将自动重连", flush=True)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="detector-1")
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    try:
        client.connect(args.host, args.port)
        client.loop_forever()
    except KeyboardInterrupt:
        print("[detector] 收到退出信号，关闭中…", flush=True)
    finally:
        client.disconnect()
        writer.close()


if __name__ == "__main__":
    sys.exit(main())

"""MQTT消费者：订阅设备遥测消息并写入SQLite（M0 D4）。

设计要点（工程交付级，非演示脚本）：
- 幂等写入: (device_id, ts) 唯一约束 + INSERT OR IGNORE，应对QoS1重复投递
- WAL模式: 允许Grafana容器并发读取，避免 "database is locked"
- 断线可观测: on_disconnect 显式告警，paho自动重连
- 优雅退出: SIGINT/Ctrl-C 时flush并关闭连接，避免事务残留
- 路径约定: data/factory.db —— 容器内外共享，D7将在compose中挂载进Grafana

用法:
    python consumer.py [--host 127.0.0.1] [--port 1883] [--db ../data/factory.db]
"""

from __future__ import annotations

import argparse
import json
import signal
import sqlite3
import sys
import threading
from pathlib import Path

import paho.mqtt.client as mqtt

TOPIC_FILTER = "factory/devices/+/telemetry"
BATCH_SIZE = 20  # 攒批写入，降低磁盘IO与锁竞争

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id   TEXT PRIMARY KEY,
    device_name TEXT NOT NULL,
    device_model TEXT,
    device_category TEXT
);

CREATE TABLE IF NOT EXISTS readings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id     TEXT NOT NULL,
    ts            TEXT NOT NULL,
    temperature_c REAL,
    vibration_mm_s REAL,
    current_a     REAL,
    axial_vibration_mm_s REAL,   -- v2.2 新增：轴向振动（软模拟 FM-03 不对中特征量）
    anomaly       INTEGER DEFAULT 0,
    inject_type   TEXT,
    UNIQUE (device_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_readings_device_ts
    ON readings (device_id, ts);
"""


class DbWriter:
    """封装SQLite写入，屏蔽表结构细节。"""

    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: paho回调在独立线程触发；跨线程写用 self.lock 串行保护
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.lock = threading.Lock()
        # 注意: 不能用WAL——Grafana容器经Docker 9p挂载读本库，WAL依赖的shm mmap在9p上
        # 会报 disk I/O error (4618)。DELETE模式无shm，跨边界读可行（见troubleshooting笔记）
        self.conn.execute("PRAGMA journal_mode=DELETE;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.buffer: list[tuple] = []
        self.written = 0
        self.duplicated = 0

    def add(self, reading: dict) -> None:
        with self.lock:
            # 设备台账：用 INSERT OR REPLACE 让型号/类别能随配置更新
            self.conn.execute(
                """INSERT INTO devices (device_id, device_name, device_model, device_category)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(device_id) DO UPDATE SET
                     device_name=excluded.device_name,
                     device_model=excluded.device_model,
                     device_category=excluded.device_category""",
                (reading["device_id"], reading.get("device_name", ""),
                 reading.get("device_model"), reading.get("device_category")),
            )
            self.buffer.append((
                reading["device_id"],
                reading["ts"],
                reading.get("temperature_c"),
                reading.get("vibration_mm_s"),
                reading.get("current_a"),
                reading.get("axial_vibration_mm_s"),   # v2.2
                1 if reading.get("anomaly") else 0,
                reading.get("inject_type"),
            ))
            if len(self.buffer) >= BATCH_SIZE:
                self._flush_locked()

    def flush(self) -> None:
        with self.lock:
            self._flush_locked()

    def _flush_locked(self) -> None:
        if not self.buffer:
            return
        before = self.conn.total_changes
        self.conn.executemany(
            """INSERT OR IGNORE INTO readings
               (device_id, ts, temperature_c, vibration_mm_s, current_a,
                axial_vibration_mm_s, anomaly, inject_type)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            self.buffer,
        )
        self.conn.commit()
        inserted = self.conn.total_changes - before
        self.written += inserted
        self.duplicated += len(self.buffer) - inserted
        self.buffer.clear()

    def close(self) -> None:
        self.flush()
        self.conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="MQTT -> SQLite consumer")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--db", default=str(Path(__file__).parent.parent / "data" / "factory.db"))
    args = parser.parse_args()

    writer = DbWriter(Path(args.db))
    received = 0

    def on_connect(c, userdata, flags, reason_code, props):
        print(f"[consumer] 已连接broker({reason_code})，订阅 {TOPIC_FILTER}", flush=True)
        c.subscribe(TOPIC_FILTER, qos=1)

    def on_message(c, userdata, msg):
        nonlocal received
        try:
            reading = json.loads(msg.payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            print(f"[consumer] 丢弃无法解析的消息: {msg.topic}", file=sys.stderr, flush=True)
            return
        if "device_id" not in reading or "ts" not in reading:
            print(f"[consumer] 丢弃缺字段消息: {msg.topic}", file=sys.stderr, flush=True)
            return
        writer.add(reading)
        received += 1
        if received % 60 == 0:
            print(f"[consumer] 已收 {received} 条 / 入库 {writer.written} 条", flush=True)

    def on_disconnect(c, userdata, flags, reason_code, props):
        # QoS1 + 自动重连会补发未确认消息；此处显式告警便于排障
        if reason_code != 0:
            print(f"[consumer] ⚠ 连接断开({reason_code})，paho将自动重连", file=sys.stderr, flush=True)

    # 显式client_id：空ID在部分broker策略下会静默互踢（今日事故根因待EMQX审计确认）
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="consumer-1")
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    client.connect(args.host, args.port)
    client.loop_start()

    def shutdown(signum, frame):
        print(f"\n[consumer] 收到退出信号，共接收 {received} 条，入库 {writer.written} 条，"
              f"去重 {writer.duplicated} 条", flush=True)
        client.loop_stop()
        client.disconnect()
        writer.close()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print(f"[consumer] 数据库: {args.db}", flush=True)
    signal.pause() if hasattr(signal, "pause") else _idle_loop(client, writer)


def _idle_loop(client, writer) -> None:
    """Windows无signal.pause，用定时flush保活主线程。"""
    import time
    try:
        while True:
            time.sleep(2)
            writer.flush()
    except KeyboardInterrupt:
        client.loop_stop()
        client.disconnect()
        writer.close()


if __name__ == "__main__":
    main()

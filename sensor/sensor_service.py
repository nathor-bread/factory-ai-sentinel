"""常驻 sensor 流服务：单进程内部做「sensor 循环 + MQTT 发布 + 断线重连」。

解决 nohup 管道（两个进程）任一个死就断流的问题。
本脚本是**单进程**，内部循环不会断；MQTT 掉线自动重连；
数据持续写 EMQX → consumer → factory.db，曲线面板不断延伸。

用法（后台常驻，无窗口）:
    pythonw sensor/sensor_service.py --interval 1 --host 127.0.0.1 --port 1883

或用 nohup（有日志文件）:
    nohup python sensor/sensor_service.py --interval 1 > data/sensor_service.log 2>&1 &
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

# 让本脚本能 import sensor_simulator
sys.path.insert(0, str(Path(__file__).parent))
import sensor_simulator as ss

import paho.mqtt.client as mqtt


class SensorService:
    """单进程常驻：sensor 循环生成读数 → 内嵌 MQTT 发布 → 断线重连。"""

    def __init__(self, host: str, port: int, interval: float):
        self.host = host
        self.port = port
        self.interval = interval
        cfg = ss.load_config()
        self.units = ss.build_units(cfg)
        self.inject_map = cfg.get("injections", {})
        self.unit_ids = list(self.units.keys())
        # 固定相位保证可重放
        self.phases = {u: 1.0 for u in self.unit_ids}
        self.tick = 0
        self._client = None
        self._connect()

    def _connect(self):
        """连接 MQTT broker，失败则 5s 后重试（断线重连）。"""
        while True:
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

                def on_connect(c, userdata, flags, reason_code, props):
                    print(f"[sensor_service] MQTT 已连接: {reason_code}", flush=True)

                client.on_connect = on_connect
                client.connect(self.host, self.port)
                client.loop_start()
                self._client = client
                print(f"[sensor_service] 已连接 {self.host}:{self.port}，开始 {self.interval}s 循环", flush=True)
                return
            except Exception as e:
                print(f"[sensor_service] MQTT 连接失败（{e}），5s 后重试…", flush=True)
                time.sleep(5)

    def _publish_one(self, reading: dict) -> None:
        """发 1 条读数到 MQTT，失败自动重连。"""
        if self._client is None:
            self._connect()
        try:
            topic = f"factory/devices/{reading['device_id']}/telemetry"
            info = self._client.publish(topic, json.dumps(reading, ensure_ascii=False), qos=1)
            info.wait_for_publish(timeout=5)
        except Exception as e:
            print(f"[sensor_service] 发布异常（{e}），重连 broker", flush=True)
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
            self._connect()

    def run_forever(self):
        """主循环：每 interval 秒对全部设备发 1 轮读数。"""
        published = 0
        while True:
            for uid in self.unit_ids:
                reading = ss.make_reading(self.units[uid], self.tick, None, self.phases[uid], self.inject_map)
                self._publish_one(reading)
                published += 1
            self.tick += 1
            if published % 60 == 0:
                print(f"[sensor_service] 已发 {published} 条（tick={self.tick}）", flush=True)
            time.sleep(self.interval)


def main():
    parser = argparse.ArgumentParser(description="常驻 sensor 流服务（单进程）")
    parser.add_argument("--interval", type=float, default=1.0, help="每轮间隔秒数（默认 1s）")
    parser.add_argument("--host", default="127.0.0.1", help="MQTT broker 地址")
    parser.add_argument("--port", type=int, default=1883, help="MQTT 端口")
    args = parser.parse_args()
    SensorService(args.host, args.port, args.interval).run_forever()


if __name__ == "__main__":
    main()

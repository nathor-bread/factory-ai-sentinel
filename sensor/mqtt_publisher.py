"""MQTT发布桥（M0 D3）：从stdin读JSON Lines，发布到MQTT broker。

管道式设计：传感器脚本与协议接入解耦——
    python sensor_simulator.py | python mqtt_publisher.py
将来接真实设备时，只需替换上游（stdin来源），本脚本不动。

topic设计: factory/devices/<device_id>/telemetry
（层级化topic是MQTT标准实践，订阅端可用 factory/devices/+ 通配符消费）

用法:
    python mqtt_publisher.py [--host 127.0.0.1] [--port 1883]
"""

from __future__ import annotations

import argparse
import json
import sys

import paho.mqtt.client as mqtt


def main() -> None:
    parser = argparse.ArgumentParser(description="stdin JSON Lines -> MQTT publisher")
    parser.add_argument("--host", default="127.0.0.1", help="MQTT broker地址")
    parser.add_argument("--port", type=int, default=1883, help="MQTT端口")
    args = parser.parse_args()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

    def on_connect(c, userdata, flags, reason_code, props):
        print(f"[publisher] 已连接broker: {reason_code}", flush=True)

    client.on_connect = on_connect
    client.connect(args.host, args.port)
    client.loop_start()

    published = 0
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                reading = json.loads(line)
            except json.JSONDecodeError:
                print(f"[publisher] 跳过非JSON行: {line[:80]}", flush=True)
                continue
            device_id = reading.get("device_id", "unknown")
            topic = f"factory/devices/{device_id}/telemetry"
            info = client.publish(topic, json.dumps(reading, ensure_ascii=False), qos=1)
            info.wait_for_publish(timeout=5)
            published += 1
            if published % 30 == 0:  # 每30条打一次心跳日志，避免刷屏
                print(f"[publisher] 已发布 {published} 条", flush=True)
    except KeyboardInterrupt:
        print(f"[publisher] 退出，共发布 {published} 条", flush=True)
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()

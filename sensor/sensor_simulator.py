"""模拟产线传感器数据发生器（M0演练项目 D2）。

模拟3台典型制造业设备（CNC机床/空压机/传送带电机）的
温度、振动、电流三路读数，支持正常曲线与异常注入两种模式。

用法:
    python sensor_simulator.py                  # 正常模式，每秒1条×3设备
    python sensor_simulator.py --inject overtemp  # 注入温度异常
    python sensor_simulator.py --inject auto      # 随机自动注入异常
    python sensor_simulator.py --count 10         # 只发10轮后退出（自检用）

输出: 每行一条JSON（JSON Lines格式，D3将原样通过MQTT发布）
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class DeviceProfile:
    """单台设备的正常运行参数基线。数值参考常见工业设备工况范围（模拟用）。"""

    device_id: str
    name: str
    temp_base: float      # 基准温度 ℃
    temp_sigma: float     # 温度噪声幅度
    vib_base: float       # 基准振动 mm/s (RMS)
    vib_sigma: float
    amp_base: float       # 基准电流 A
    amp_sigma: float


# 3台设备：一台机床、一台空压机、一台传送带电机
DEVICES: list[DeviceProfile] = [
    DeviceProfile("dev-001", "CNC机床主轴", temp_base=62.0, temp_sigma=1.5,
                  vib_base=2.8, vib_sigma=0.3, amp_base=15.0, amp_sigma=0.8),
    DeviceProfile("dev-002", "空压机", temp_base=78.0, temp_sigma=2.0,
                  vib_base=4.5, vib_sigma=0.5, amp_base=22.0, amp_sigma=1.2),
    DeviceProfile("dev-003", "传送带电机", temp_base=55.0, temp_sigma=1.2,
                  vib_base=1.9, vib_sigma=0.2, amp_base=8.5, amp_sigma=0.5),
]

# 异常注入规则: 注入类型 -> (设备索引, 指标, 偏离函数)
INJECTIONS = {
    "overtemp": (0, "temperature_c", lambda base, sigma: base + 35 + random.uniform(0, 10)),
    "vibration": (1, "vibration_mm_s", lambda base, sigma: base * 3 + random.uniform(0, 2)),
    "overcurrent": (2, "current_a", lambda base, sigma: base * 1.8 + random.uniform(0, 3)),
}


def read_once(device: DeviceProfile, tick: int) -> dict:
    """生成一台设备的一次读数。用正弦叠加模拟设备负荷的周期波动。"""
    load_wave = random.uniform(-1.0, 1.0) * 0.1  # 负荷轻微波动
    return {
        "temperature_c": round(device.temp_base * (1 + load_wave)
                               + random.gauss(0, device.temp_sigma), 2),
        "vibration_mm_s": round(max(0.1, device.vib_base
                                    + 0.3 * math.sin(tick / 30)
                                    + random.gauss(0, device.vib_sigma)), 3),
        "current_a": round(device.amp_base * (1 + load_wave)
                           + random.gauss(0, device.amp_sigma), 2),
    }


def make_reading(device: DeviceProfile, tick: int, inject: str | None) -> dict:
    """组装一条完整读数记录；若处于注入状态则应用异常偏离。"""
    metrics = read_once(device, tick)
    anomaly = False
    if inject == "auto":
        # 自动模式：每台设备约2%概率出现异常
        kind = random.choice(list(INJECTIONS.keys())) if random.random() < 0.02 else None
    else:
        kind = inject
    if kind:
        dev_idx, metric, deviate = INJECTIONS[kind]
        if device.device_id == DEVICES[dev_idx].device_id:
            metrics[metric] = round(deviate(metrics[metric], 1.0), 2)
            anomaly = True
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "device_id": device.device_id,
        "device_name": device.name,
        "anomaly": anomaly,
        **metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="模拟产线传感器数据发生器")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔秒数，默认1.0")
    parser.add_argument("--inject", choices=[*INJECTIONS.keys(), "auto", "none"],
                        default="none", help="异常注入类型；auto为随机注入")
    parser.add_argument("--count", type=int, default=0, help="发送轮数，0=无限")
    args = parser.parse_args()

    inject = None if args.inject == "none" else args.inject
    tick = 0
    try:
        while args.count == 0 or tick < args.count:
            for device in DEVICES:
                reading = make_reading(device, tick, inject)
                print(json.dumps(reading, ensure_ascii=False), flush=True)
            tick += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"[sensor] 已停止，共发送 {tick} 轮", flush=True)


if __name__ == "__main__":
    main()

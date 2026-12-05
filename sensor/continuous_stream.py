"""持续随机数据流生成器（M0 演示用，常驻不退出）。

设计目标：让看板"一直长、异常随机冒"——
  - 每 30s 正常数据 + 10s 异常数据，循环不退出
  - 异常窗口内：**随机时刻已定（窗口边界）、随机类型、随机设备**
  - 异常类型从配置 injections 里随机挑（bearing_wear/overtemp/overcurrent/...）
  - 随机设备：从该类型 targets 里随机挑 1 台注入，其余设备该窗口保持正常

输出：JSON Lines 到 stdout，接 mqtt_publisher 发布。

用法：
  python continuous_stream.py            # 常驻
  python continuous_stream.py --cycle 30 --abnormal 10   # 自定义节奏

一键关停：这是后台常驻进程，不需要时直接 Stop 该后台任务即可（不碰其他进程）。
"""

from __future__ import annotations

import argparse
import json
import random
import time

# 复用 sensor_simulator 的设备构建与读数生成（参数仍唯一来源 equipment.yaml）
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sensor_simulator import load_config, build_units, make_reading, Unit


def pick_random_injection(inject_map: dict, unit_ids: list[str]) -> tuple[str, str] | None:
    """随机挑一种注入类型 + 该类型下随机一台设备。

    返回 (inject_type, target_device)；若无任何注入可用则返回 None。
    """
    # 只保留"当前设备集里有 targets"的注入类型
    usable = {k: spec for k, spec in inject_map.items()
              if any(t in unit_ids for t in spec.get("targets", []))}
    if not usable:
        return None
    inj_type = random.choice(list(usable))
    target = random.choice([t for t in usable[inj_type]["targets"] if t in unit_ids])
    return inj_type, target


def main() -> None:
    parser = argparse.ArgumentParser(description="持续随机数据流生成器（常驻）")
    parser.add_argument("--cycle", type=int, default=30,
                        help="每个周期正常数据秒数（默认30）")
    parser.add_argument("--abnormal", type=int, default=10,
                        help="每个周期异常数据秒数（默认10）")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔秒（默认1）")
    args = parser.parse_args()

    cfg = load_config()
    units_all = build_units(cfg)
    unit_ids = list(units_all)
    inject_map = cfg["injections"]

    print(f"[stream] 持续随机数据流启动：正常{args.cycle}s + 异常{args.abnormal}s 循环，"
          f"设备 {len(unit_ids)} 台（{', '.join(unit_ids)}）", flush=True)
    print(f"[stream] 异常随机类型：{', '.join(k for k in inject_map)}；"
          f"每窗口随机挑 1 台注入", flush=True)

    tick = 0
    cycle_total = args.cycle + args.abnormal
    loop_no = 0
    try:
        while True:
            # 决定本 tick 属于正常段还是异常段
            phase_idx = tick % cycle_total
            in_abnormal = phase_idx >= args.cycle

            inj_type, target = (None, None)
            if in_abnormal:
                picked = pick_random_injection(inject_map, unit_ids)
                if picked:
                    inj_type, target = picked
                if tick % cycle_total == args.cycle:
                    loop_no += 1
                    print(f"[stream] ▶ 第{loop_no}个异常窗口：类型={inj_type} 设备={target}",
                          flush=True)

            for uid in unit_ids:
                # 只有被随机选中的那台设备在异常窗口内注入，其余设备正常
                inj = inj_type if (in_abnormal and uid == target) else None
                reading = make_reading(units_all[uid], tick, inj,
                                       random.uniform(0, 2 * 3.14), inject_map)
                print(json.dumps(reading, ensure_ascii=False), flush=True)

            tick += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"[stream] 已停止，共 {tick} 轮", flush=True)


if __name__ == "__main__":
    main()

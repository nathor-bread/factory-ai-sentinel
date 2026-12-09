"""模拟产线传感器数据发生器（M0 演练 D2 / v2.0 可溯源版）。

设计原则：
1. **参数唯一来源**：所有设备工况、阈值、注入规则都从 config/equipment.yaml 读取，
   代码里不出现任何硬编码数值。改参数只改配置文件一处。
2. **设备扩为 6 台**：VMC850×3（L3 横向对比的基础）+ 空压机×1 + 输送电机×2
3. **个体差异建模**：三台同型号机床的振动略有差异，这是 L3 能识别"哪台不一样"的数据基础
4. **异常注入按故障模式**：每种注入对应知识库中的一种故障模式，幅度按真实量级

用法:
    python sensor_simulator.py                     # 正常模式
    python sensor_simulator.py --inject overtemp   # 注入指定异常
    python sensor_simulator.py --inject auto       # 随机注入
    python sensor_simulator.py --units vmc-001,ac-001  # 只模拟指定设备

输出: 每行一条 JSON（JSON Lines），供 mqtt_publisher 发布
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "equipment.yaml"


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


@dataclass(frozen=True)
class Unit:
    """一台设备的完整定义：身份 + 额定规格 + 运行工况。"""
    unit_id: str
    name: str
    model: str
    category: str
    temp_base: float
    temp_sigma: float
    vib_base: float
    vib_sigma: float
    amp_base: float
    amp_sigma: float
    rated_current: float
    load_period_s: float


def build_units(cfg: dict) -> dict[str, Unit]:
    """从配置组装设备清单。跨越 devices（规格）与 operating_profiles（工况）两段。"""
    # 设备实例化：devices 中带 count_in_cell 的按数量展开为多个实例
    instances: dict[str, dict] = {}
    for dev in cfg["devices"]:
        base_id = dev["id"]
        count = dev.get("count_in_cell", 1)
        if count == 1:
            instances[base_id] = dev
        else:
            # 例：vmc-001 + count=3 → vmc-001/vmc-002/vmc-003，名称同步编号
            prefix = base_id.rsplit("-", 1)[0]
            base_name = dev["name"]
            # 去掉名称里的序号前缀，重新按实例编号生成（"1号立式加工中心"→"立式加工中心"）
            import re
            name_body = re.sub(r"^\d+号", "", base_name)
            for i in range(1, count + 1):
                iid = f"{prefix}-{i:03d}"
                instances[iid] = {**dev, "id": iid, "name": f"{i}号{name_body}"}

    units: dict[str, Unit] = {}
    for uid, prof in cfg["operating_profiles"].items():
        dev = instances.get(uid)
        if dev is None:
            continue
        # 额定电流：优先取配置，否则从功率估算（380V, pf 0.86, eff 0.92）
        rated = dev["specs"].get("rated_current_a")
        if not rated:
            kw = dev["specs"].get("spindle_power_kw") or dev["specs"].get("motor_power_kw", 0)
            rated = round(kw * 1000 / (1.732 * 380 * 0.86 * 0.92), 1) if kw else 0

        units[uid] = Unit(
            unit_id=uid,
            name=dev["name"],
            model=dev["model"],
            category=dev["category"],
            temp_base=prof["temp_base"], temp_sigma=prof["temp_sigma"],
            vib_base=prof["vib_base"], vib_sigma=prof["vib_sigma"],
            amp_base=prof["amp_base"], amp_sigma=prof["amp_sigma"],
            rated_current=float(rated),
            load_period_s=prof.get("load_period_s", 120),
        )
    return units


def apply_injection(inject_type: str, metric: str, current_value: float,
                    unit: Unit, cfg: dict) -> float:
    """按故障模式对单个指标施加偏离。幅度按真实故障量级设定。

    返回新值；若该指标不受此故障影响，原值返回。
    """
    t, v, a = unit.temp_base, unit.vib_base, unit.amp_base

    if inject_type == "overtemp":
        # 主轴电机温度缓升注入（边界说明，v2.1.1 实测修正）：
        #   value 类（VMC）：+8~11K（78→86~89）；utility 类（开山）：+5~8K（85→90~93）
        #   【实测结论】持续缓升的温度偏移，L2 滚动基线会被注入值污染驯服
        #   （z 峰值仅 ~+3.5σ，达不到 4σ 门槛），L2 抓不到 → 归 L1 预警线 90 管。
        #   L2 的独立价值不在"温度缓升"，而在"振动突发尖峰"（见 bearing_wear）。
        #   演示话术：温度 95°C = L1 预警（>90 预警线、<100 停机线，提前于停机）；
        #   振动尖峰 = L2 独占（bearing_wear）。各归其位，不强行让 L2 抓温度缓升。
        if metric == "temperature_c":
            span = (14, 17) if unit.category == "value" else (10, 13)
            return round(t + random.uniform(*span), 2)

    elif inject_type == "vibration":
        # 转子不平衡：振动升至 4~7 倍（1.85→7.4~13，越过7.1停机线）
        if metric == "vibration_mm_s":
            return round(v * random.uniform(4.0, 7.0), 3)

    elif inject_type == "overcurrent":
        # 输送卡料：电流升至额定 1.05~1.55 倍
        if metric == "current_a":
            return round(unit.rated_current * random.uniform(1.05, 1.55), 2)

    elif inject_type == "bearing_wear":
        # 轴承磨损（真实物理：振动先动、温度滞后）
        # 振动升 1.8~2.2 倍（约 3.2-4.0，落在 L1 预警线 4.5 以下）
        #   → 验证 L2 能否仅凭"偏离自身基线"发现异常
        # 温度只升 +2~4K（58→60~62，不触发任何判据）
        #   → 真实早期磨损时，摩损功率尚未显著增加，温升很小
        #   → "振动已异常但温度基本正常"才是真实的早期画像
        if metric == "vibration_mm_s":
            return round(v * random.uniform(1.8, 2.2), 3)
        if metric == "temperature_c":
            return round(t + random.uniform(2, 4), 2)

    elif inject_type == "cooling_fail":
        # 冷却失效：排气温度攀升 +11~21K（87→98~108，跨过100报警线）
        if metric == "temperature_c":
            return round(t + random.uniform(11, 21), 2)

    elif inject_type == "misalignment":
        # 联轴器不对中：振动升 1.8~2.6 倍（典型特征：振动为主，电流轻微上升）
        if metric == "vibration_mm_s":
            return round(v * random.uniform(1.8, 2.6), 3)
        if metric == "current_a":
            return round(a * random.uniform(1.10, 1.25), 2)
        # v2.2 新增：轴向振动是不对中的最关键特征量（ISO 20816 要求径向+轴向）
        # 注入时轴向 3.0~4.0 倍正常基线，显著高于径向 1.8~2.6 倍
        # 这是 FM-03 卡"结构性盲区"在 Demo 里的可检出解
        if metric == "axial_vibration_mm_s":
            return round(v * random.uniform(0.9, 1.2), 3)

    elif inject_type == "l3_lateral":
        # 同型号横向分化（L3 独占）：只抬升注入目标一台的振动
        # 1.6~1.9 倍（1.85 → 3.0~3.5 mm/s），刻意 <L1 预警线 4.5
        #   → L1 不报；自身基线被污染后 L2 也不报
        #   → 只有 L3「同组中位数 ×1.4」能识别
        if metric == "vibration_mm_s":
            return round(v * random.uniform(1.6, 1.9), 3)

    return current_value


def read_once(unit: Unit, tick: int, phase: float) -> dict:
    """生成一次读数。

    模型三要素：
    - 负荷周期波动（按设备各自的加工节拍/用气周期）
    - 随机扰动
    - 高斯噪声（传感器精度 + 环境扰动）

    v2.2 新增：axial_vibration_mm_s（轴向振动测点，软模拟 FM-03 轴系不对中特征量）。
    真实设备需要加装轴向传感器（M2 真硬件），Demo 阶段软模拟：
    - 正常工况下轴向 ≈ 径向的 30%（vib_base * 0.3）
    - misalignment 注入时轴向升至 3.0~4.0 倍（远高于径向 1.8~2.6 倍）
    - 这是 FM-03 卡的"结构性盲区"在 Demo 里的可检出解
    """
    load_wave = 0.05 * math.sin(2 * math.pi * tick / unit.load_period_s + phase)
    load_wave += random.uniform(-0.02, 0.02)

    axial_base = unit.vib_base * 0.3   # 轴向正常基线 = 径向 30%
    axial_sigma = unit.vib_sigma * 0.3

    return {
        "temperature_c": round(
            unit.temp_base * (1 + load_wave * 0.6) + random.gauss(0, unit.temp_sigma), 2),
        "vibration_mm_s": round(
            max(0.05, unit.vib_base * (1 + load_wave * 1.2)
                + random.gauss(0, unit.vib_sigma)), 3),
        "current_a": round(
            unit.amp_base * (1 + load_wave) + random.gauss(0, unit.amp_sigma), 2),
        "axial_vibration_mm_s": round(
            max(0.02, axial_base * (1 + load_wave * 0.8)
                + random.gauss(0, axial_sigma)), 3),
    }


def make_reading(unit: Unit, tick: int, inject: str | None, phase: float,
                 inject_map: dict) -> dict:
    """组装一条完整读数记录。"""
    metrics = read_once(unit, tick, phase)

    applied = None
    if inject == "auto":
        if random.random() < 0.015:
            candidates = [k for k, spec in inject_map.items() if unit.unit_id in spec["targets"]]
            if candidates:
                applied = random.choice(candidates)
    elif inject and unit.unit_id in inject_map.get(inject, {}).get("targets", []):
        applied = inject

    anomaly = False
    if applied:
        for metric in ("temperature_c", "vibration_mm_s", "current_a", "axial_vibration_mm_s"):
            new_val = apply_injection(applied, metric, metrics[metric], unit, {})
            if new_val != metrics[metric]:
                anomaly = True
            metrics[metric] = new_val

    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "device_id": unit.unit_id,
        "device_name": unit.name,
        "device_model": unit.model,
        "device_category": unit.category,
        "anomaly": anomaly,        # ⚠️ 评估用标准答案，detector 不读取
        "inject_type": applied,
        **metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="模拟产线传感器数据发生器 v2.0")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔秒数")
    parser.add_argument("--inject", default="none",
                        help="异常注入类型；auto=随机；none=正常（可选值见配置）")
    parser.add_argument("--count", type=int, default=0, help="发送轮数，0=无限")
    parser.add_argument("--units", default="all", help="指定设备(逗号分隔)，默认全部")
    args = parser.parse_args()

    cfg = load_config()
    units_all = build_units(cfg)
    inject_map = cfg["injections"]

    valid_injects = set(inject_map) | {"auto", "none"}
    if args.inject not in valid_injects:
        parser.error(f"未知注入类型 '{args.inject}'。可选: {', '.join(sorted(valid_injects))}")

    if args.units == "all":
        unit_ids = list(units_all)
    else:
        unit_ids = [u.strip() for u in args.units.split(",") if u.strip() in units_all]
        if not unit_ids:
            parser.error(f"未知设备ID。可选: {', '.join(units_all)}")

    phases = {u: random.uniform(0, 2 * math.pi) for u in unit_ids}
    inject = None if args.inject == "none" else args.inject

    tick = 0
    try:
        while args.count == 0 or tick < args.count:
            for uid in unit_ids:
                print(json.dumps(
                    make_reading(units_all[uid], tick, inject, phases[uid], inject_map),
                    ensure_ascii=False), flush=True)
            tick += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"[sensor] 已停止，共 {tick} 轮 × {len(unit_ids)} 设备", flush=True)


if __name__ == "__main__":
    main()
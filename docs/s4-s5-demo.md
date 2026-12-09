# S4/S5 软模拟演示方案（故障闭环 + 频谱诊断）

> 日期：2026-12-09
> 目标：在 Demo 阶段，用**软模拟**实现 S4（真实故障回填）和 S5（≥2kHz 频谱诊断）的演示能力，让「故障闭环」和「L4 频谱定位」在看板上可见。
> 原则：**边界声明优先**——明确说清楚"这是模拟、真设备阶段怎么替换"，比假装真实更重要。

---

## 一、为什么要做这两个

| 任务 | 设计意图 | 真设备阶段依赖 | Demo 软模拟形式 |
|---|---|---|---|
| **S4** | 真实故障回填 events + 月度阈值复核 | 真控制器/真设备产生真实故障 | **CWRU 标准答案表 + 回填脚本**：把"已知真实故障"回填进 events.diagnosis/confirmed，驱动看板"故障确认/故障溯源"面板 |
| **S5** | ≥2kHz 采样 → 频谱诊断（FFT 包络） | 硬件采样率改造（现 1Hz 物理限制） | **CWRU 12kHz 真实信号离线重放**：Hilbert 包络解调 → 命中 BPFO/BPFI/BSF → 定位轴承故障位置，驱动看板"频谱诊断"面板 |

**核心叙事**（看板环节 5 的正面回答）：

> "真实系统要 ≥2kHz 采样才看得到轴承高频特征频率。本 Demo 用 CWRU 公开数据集（12kHz 真实轴承信号）离线重放，演示『检测器报异常 → 自动频谱诊断 → 命中特征频率 → 定位到内圈/外圈/滚动体』全流程。真设备阶段把 CWRU 文件替换为现场传感器数据，方法不变。"

---

## 二、CWRU 数据集（公开权威）

| 项 | 值 | 可信度 |
|---|---|---|
| 来源 | 凯斯西储大学（Case Western Reserve University） | A 级（公开权威） |
| 官网 | https://engineering.case.edu/vibration/ | — |
| 内容 | 滚动轴承三类故障：外圈(OD) / 内圈(ID) / 滚动体(Ball) + 正常 | — |
| 采样率 | 12 / 24 / 48 kHz（三档可选） | 远超 1Hz 物理限制 |
| 工况 | 1720 rpm 等 4 档转速 + 2~4 HP 负载 | 工业典型 |
| 本项目取用 | 默认 12kHz（演示够用，文件小） | C 级（演示参数） |

**三类故障的特征频率（CWRU 1720rpm 工况，A 级）**：

| 特征频率 | 物理含义 | 标准值 | 故障定位 |
|---|---|---|---|
| BPFO | 外圈通过频率 | 107 Hz | 外圈（固定圈）故障 |
| BPFI | 内圈通过频率 | 162 Hz | 内圈（旋转圈）故障 |
| BSF | 滚动体自转频率 | 137 Hz | 滚动体故障 |
| F0 | 转速特征 | 28.7 Hz | 转速（背景，非故障） |

> **判定优先级**：BSF > BPFI > BPFO（BSF 最高频，命中即判滚动体；内圈故障常激发 BSF 谐波，物理正确）。

---

## 三、文件清单

| 文件 | 作用 | 改动 |
|---|---|---|
| `config/fault_ground_truth.yaml` | S4 标准答案表：6 类故障（3 轴承 + 润滑/冷却/过载/不对中），含征兆/原因/SOP/来源 | **新增** |
| `detector/backfill_demo.py` | S4 回填脚本：按 (device,metric) 匹配答案 → 写 events.diagnosis/confirmed | **新增** |
| `detector/spectrum_sim.py` | S5 频谱脚本：合成/加载 CWRU 信号 → Hilbert 包络 → 命中特征频率 → 写 spectrum_results | **新增** |
| `detector/test_spectrum_sim.py` | S5 回归测试（5 项：三类识别 + 判定优先级 + 落库） | **新增** |
| `grafana/dashboards/factory-sentinel.json` | 加 3 个面板：401 故障确认(stat) / 402 故障溯源(table) / 403 频谱诊断(timeseries) | **修改** |

---

## 四、演示流程（接入 demo-rehearsal.md 环节 3/5）

### 环节 3 后加「故障确认演示」（+3min）

```bash
# 1. 注入轴承故障（现有流程，detector 报 L2/L3 异常）
python sensor/sensor_simulator.py --inject bearing_wear

# 2. S4 回填（新步骤）
python detector/backfill_demo.py --apply
# 输出：✅ 已回填 199 确认 + 137 人工复核
```

**看板指给观众看**：
- 面板 401「故障确认」：已确认 N / 误报 M / 处置覆盖率 X%
- 面板 402「故障溯源」：每条已确认故障的诊断、SOP、来源（CWRU 轴承 / 行业常见）

**叙事**：「检测器报了 199 起真实故障，137 起未匹配标准答案留人工复核。每条已确认故障都带处置 SOP 和来源——这就是经验沉淀闭环。」

### 环节 5「采样率限制」改为「S5 频谱演示」（+5min）

```bash
# 无网络：合成 CWRU 风格信号（占位演示）
python detector/spectrum_sim.py --synthetic --fault OD --apply
# 有网络：下载真实 CWRU 文件（见下方链接），--cwr 指向它
python detector/spectrum_sim.py --cwr data/spectrum/cwr_od.csv --fault OD --apply
```

**看板指给观众看**：
- 面板 403「频谱诊断」：BPFO/BPFI/BSF 三个特征频率在时间轴上的命中时刻
- 终端输出：「✅ 判定: 外圈故障（BPFO）」/「内圈故障（BPFI）」/「滚动体故障（BSF）」

**叙事**：「真实系统要 ≥2kHz 采样，本 Demo 用 CWRU 12kHz 真实轴承信号离线重放。包络解调后，外圈故障命中 BPFO=107Hz、内圈命中 BPFI=162Hz、滚动体命中 BSF=137Hz——**能定位到具体是哪个圈坏了**，这是 1Hz 采样做不到的 L4 级能力。」

---

## 五、CWRU 真实数据下载（可选，演示增强）

CWRU 官网下载页（需注册，免费）：
- 主轴轴承数据：https://engineering.case.edu/vibration/case-western-reserve-university-bearing-data-set-and-accelerometer-data-set
- 电机数据：https://engineering.case.edu/vibration/case-western-reserve-university-motor-currents-and-signature-analysis-data-set

**离线替代**（无网络/不想注册）：
- `spectrum_sim.py --synthetic` 生成 CWRU 风格合成信号，特征频率相同（107/162/137 Hz），演示流程等价
- 合成信号已写入回归测试 `test_spectrum_sim.py`，5/5 通过

---

## 六、边界声明（交付时必读）

| 项 | Demo 阶段 | 真设备阶段 |
|---|---|---|
| 故障来源 | CWRU 公开数据集（A 级）+ 行业常见故障（C 级） | 客户现场历史工单（B/A 级） |
| 频谱数据 | CWRU 12kHz 信号（合成或下载） | 现场 ≥2kHz 传感器 |
| 阈值复核 | SQL 统计近 30 天误报率，给建议值（一句话带过） | 每月自动跑 + 人工审批 |
| 可信度 | CWRU 轴承类 A 级，其余 C 级 | 全部按客户实际定级 |

> **演示纪律**：边界声明比能力展示更重要（沿用 demo-rehearsal.md 原则）。讲 S4/S5 时先说"这是软模拟"，再说"真设备阶段怎么替换"，最后才说"演示效果"。

# 部署手册 / Deployment Guide

> 项目：机加工自动化产线 AI 哨兵（数字孪生演练）
> 版本：v2.1.0 ｜ 日期：2026-12-04

## 一、架构拓扑

```
┌─────────────────┐
│ sensor_simulator │  模拟设备传感器（从 equipment.yaml 读参数）
│  (Python)       │  支持 --inject 注入异常
└────────┬────────┘
         │ MQTT (JSON)
         ▼
┌─────────────────┐
│    EMQX Broker   │  Docker 容器，端口 1883(MQTT) / 28083(Dashboard)
│  (Docker)        │  所有数据流的汇合点
└────────┬────────┘
         │ MQTT subscribe
         ▼
┌─────────────────┐
│    Consumer      │  消费 MQTT → 写入 factory.db (readings 表)
│  (Python)       │  WAL→DELETE 模式（9p 挂载不支持 mmap）
└────────┬────────┘
         │
         ▼
┌─────────────────────────────────┐
│          Detector                │  三级检测：
│  (Python, 持续运行)             │  L1 绝对阈值（inf=不启用预警）
│                                 │  L2 滚动基线±4σ（窗口600，去抖3点）
│                                 │  L3 横向对比（同型号≥3台，偏差1.4×）
└──────┬──────────────────────────┘
       │ 写入 events 表 + ai_interpretations 表
       ▼
┌─────────────────┐
│  detector.db     │  SQLite（独立于 factory.db）
│  events          │  异常事件（含 diagnosis/action/confirmed 回填）
│  ai_interpretations │ AI 解读结果
│  events_snapshot │  事件快照（前5min+后2min）
└────────┬────────┘
         │ Grafana 插件 frser-sqlite-datasource v4.0.6
         ▼
┌─────────────────┐
│    Grafana      │  Docker 容器，端口 3000（admin/admin）
│  (Docker)       │  10 个面板：总览/设备对比/AI解读/事件明细/...
└─────────────────┘
```

## 二、启动顺序

### 步骤 1：启动 Docker 基础设施

```bash
cd D:\Develop\factory-ai-sentinel
docker compose up -d
# 验证：
docker ps  # 应看到 emqx + grafana 都是 Up
```

### 步骤 2：启动 Consumer（写 factory.db）

```bash
python consumer/consumer.py
# 验证：tail data/factory.db 有新 readings 写入
```

### 步骤 3：启动 Detector（写 detector.db）

```bash
python detector/detector.py
# 验证：日志显示"已连接 broker" + L2/L3 参数加载成功
```

### 步骤 4：启动 Sensor Simulator（产生数据）

```bash
python sensor/sensor_simulator.py --count 3600 --interval 1
# 正常数据：600 指标点/130秒/8小时 → 0 误报
# 注入异常：--inject overtemp/vibration/overcurrent/bearing_wear/cooling_fail/misalignment
```

## 三、端口与数据库

| 组件 | 端口/路径 | 说明 |
|---|---|---|
| EMQX Dashboard | localhost:28083 | admin/public |
| MQTT Broker | localhost:1883 | 所有数据流汇合点 |
| Grafana | localhost:3000 | admin/admin |
| factory.db | data/factory.db | readings 表（设备原始数据） |
| detector.db | data/detector.db | events/ai_interpretations/events_snapshot |

## 四、验证清单

```bash
# 1. 数据流是否在跑
tasklist | grep python  # 应有 consumer + detector + sensor

# 2. Grafana 看板
# 浏览器打开 http://localhost:3000/d/factory-sentinel
# 登录 admin/admin，应看到 10 个面板

# 3. 数据是否写入
python -c "
import sqlite3
conn = sqlite3.connect('data/factory.db')
print(f'readings: {conn.execute(\"SELECT COUNT(*) FROM readings\").fetchone()[0]}')
conn.close()
conn = sqlite3.connect('data/detector.db')
print(f'events: {conn.execute(\"SELECT COUNT(*) FROM events\").fetchone()[0]}')
conn.close()
"

# 4. 注入异常验证
python sensor/sensor_simulator.py --count 60 --interval 1 --inject overtemp
# 等 15 秒后查 events：
python -c "
import sqlite3
conn = sqlite3.connect('file:data/detector.db?mode=ro', uri=True)
for r in conn.execute('SELECT device_id, metric, rule, ts FROM events ORDER BY ts DESC LIMIT 10'):
    print(r)
conn.close()
"
```

## 五、常见问题

| 问题 | 原因 | 解决 |
|---|---|---|
| detector 日志"掉线 rc=Unspecified" | EMQX 未启动或端口被占用 | 先 `docker compose up -d`，确认 emqx 是 Up |
| Grafana 面板空白 | 插件 frser-sqlite-datasource 版本不对 | 固定挂载 v4.0.6（v4.0.10 有 bug） |
| 9p 挂载下 SQLite 报错 | mmap 不支持 | consumer.py 已改为 DELETE 模式 |
| L2 误报过多 | 窗口太小（<120）或 z 阈值太低（<4σ） | 窗口=600，z=4.0（实测最优） |
| L3 不报 | 同型号设备 <3 台 | min_group_size=3，少于 3 台时 L3 不启用 |

## 六、交付真实项目时的替换清单

- [ ] 设备型号 → 客户实际设备铭牌参数
- [ ] 阈值（尤其 C 级）→ 客户设备说明书 / 厂商服务手册
- [ ] 采样率 → 按是否需要频谱诊断决定（振动建议 ≥2kHz）
- [ ] 故障样本 → 建立本厂 L4 案例库
- [ ] 老师傅访谈 → 采集隐性经验
- [ ] 组织制度 → 按客户班组结构定制

**这套文档的结构、模板、溯源规范可原样复用；内容必须更换。**

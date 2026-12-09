---
id: REF-DATA-01
type: reference
title: 数据链路与数据质量说明
source_grade: C
updated: 2026-12-09
status: v2.2
---

# 数据链路与数据质量说明

> **本文件的定位**：说明数据从**传感器 → 工厂库 → 检测器 → 解读 → 面板**的完整链路，
> 以及每一环的数据质量约束。用于两件事：
> ① 排查数据异常；② 向客户说明"数据的可信度来自哪里"。

---

## 一、数据链路

```
[传感器/PLC]
    ↓ 采集（1 Hz）
[factory.db]  原始读数 + source_cursor（增量水位）
    ↓ detector.py 增量轮询（按 cursor）
[detector.db] events 表（三级检测结果 + 基线 + σ + 判定依据）
    ↓ ai_explain.py（检索知识 → 组装 prompt → 调 LLM）
[detector.db] ai_interpretations 表（severity/cause/actions/sop/confidence）
    ↓
[Grafana] 14 个面板（经 frser-sqlite-datasource 直读 SQLite）
```

**关键设计**：Grafana **直读 SQLite**，不经中间服务层。
好处是链路短、无缓存一致性问题；代价是每次查询直接打库——
事件量到十万级时需要考虑加聚合层。

---

## 二、两个数据库的职责

| 库 | 表 | 职责 | 生命周期 |
|---|---|---|---|
| factory.db | readings / alarms | 工厂侧原始数据 + 控制器报警记录 | 仿真时清库重跑；**不进 git** |
| detector.db | events / ai_interpretations | 检测结果 + AI 解读 | 累积保留；**不进 git** |

**为什么都不进 git**：数据文件体积大且是运行产物，版本库里只放代码与配置。
迁移靠重建，不靠 diff。

**events 表关键字段**：

| 字段 | 含义 | 备注 |
|---|---|---|
| id | 事件主键 | 自增；**重新播种后会整体位移** |
| ts | 事件时间（UTC ISO8601） | 与 readings 对齐 |
| device_id / metric | 设备与指标 | 见 REF-METRIC-01 |
| value / baseline / z | 实测值 / 基线 / 偏离σ | L2 判据的输入 |
| rule | L1 / L2 / L3 | 哪条规则触发 |
| level | 预警 / 停机 | 严重程度 |
| detail | 判定依据（人话） | 面板直接显示，避免"只给结论不给依据" |
| diagnosis / action | 实际原因 / 处置措施 | 检测器规则能直接判定的部分（不含 AI 解读） |

**注意**：events 的 `id` 是自增主键，**重新播种（清库重跑）后会整体位移**。
这会导致旧的 ai_interpretations 变成孤儿记录——
`detector/cleanup_orphans.py` 就是为此准备的（按 ts+device+metric 重映射或清理）。

---

## 三、增量水位（source_cursor）

| 项 | 内容 |
|---|---|
| 位置 | detector.db 的 source_cursor 表，key='factory' |
| 作用 | 记录已处理到的 factory.db 最大 id，**只处理新数据** |
| 重置 | `detector.py --reset-cursor` 清空 → 全量重放 |
| 必要性 | 避免每轮全表扫描；保证重启后不重复处理 |

**常见故障与处置**：

| 现象 | 原因 | 处置 |
|---|---|---|
| 新事件一直进不来 | cursor 指向了错误位置 | `--reset-cursor` 重置后重跑 |
| 同一事件重复处理 | cursor 未提交 | 检查事务提交逻辑 |
| 改了仿真数据但事件没变 | cursor 已过新数据区间 | `--reset-cursor` |

---

## 四、数据质量约束

| 约束 | 原因 | 违反后果 |
|---|---|---|
| 采样率 ≥1 Hz | 检测规则的最小时间分辨率 | 瞬时事件漏检 |
| 时间戳必须带时区 | 跨系统对齐 | 跨时区时序错乱 |
| 基线必须排除异常时段 | L2 判据的前提 | **系统性漏检**（最危险的一类） |
| 空值必须显式处理 | 传感器断线 | 误判为极端值触发 L1 |
| 事件 id 变动后须清理孤儿解读 | 自增主键位移 | 面板显示幽灵事件 |

**基线污染是最危险的一类**：它不报错、不告警，只是让后续同类故障"看不见"。
因此基线更新逻辑必须显式排除判定为异常的点（见 detector.py 的基线更新实现）。

---

## 五、AI 解读的数据质量

| 环节 | 约束 | 实现位置 |
|---|---|---|
| 知识引用 | 只能引用白名单内的编号 | prompts/diagnose-system.md + id_whitelist |
| 实测值 | 只能引用上下文里的实测数据 | 同上 |
| 未测物理量 | 不得写成实测值，只能标来源等级 | 同上 |
| JSON 格式 | 必须可解析 | ai_explain.py 的解析 + 失败不入库 |
| 失败处理 | 解析失败不入库，留待下一轮重试 | detector._auto_explain_unread |

**实测结果（2026-12-09 全量 336 条）**：幻觉引用 0、空字段 0、SOP 覆盖 100%。

---

## 六、已知的系统级限制

| 限制 | 影响 | 缓解 |
|---|---|---|
| 采样率 1 Hz | 瞬时事件漏检（L4 频谱不可用） | 接 PLC/控制器信号；或提高采样率 |
| L3 无同伴 | 横向对比实际空转 | 扩充同类设备台账 |
| 无排气压力测点 | 压力类故障仅提示 | 接控制器 0-10V/4-20mA（低成本） |
| Grafana 直读 SQLite | 事件量到十万级时查询变慢 | 到量后加聚合层 |

这些限制在 REF-CAPABILITY-01 有对应的加装建议清单。

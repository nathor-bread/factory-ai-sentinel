# 明天验证清单（2026-12-04）

> 昨晚（12-03）已完成 v2.0 重构。这份清单按**由浅入深**组织，你可以顺着走一遍。
> 每一步都标了「看什么」和「想什么」——后者比前者重要。

---

## 〇、环境状态（先确认）

```bash
# 容器状态
docker ps   # 应看到 emqx + grafana 都是 Up

# 数据流是否在跑
tasklist | grep python   # 应有 4 个（consumer、detector、sensor、publisher）
```

如果进程没了，用这三条重启（各自开一个终端）：

```bash
cd D:\Develop\factory-ai-sentinel
D:\Develop\Python315\python.exe consumer\consumer.py
D:\Develop\Python315\python.exe detector\detector.py
D:\Develop\Python315\python.exe sensor\sensor_simulator.py --interval 2 | D:\Develop\Python315\python.exe sensor\mqtt_publisher.py
```

---

## 一、看板（5 分钟）

打开 `http://localhost:3000/d/factory-sentinel`，登录 `admin/admin`。

**你应该看到 9 个面板**，重点看前 5 个新的：

| 面板 | 看什么 | 想什么 |
|---|---|---|
| **三台机床振动对比** | 三条曲线几乎重合，但 vmc-002 略高 | 这就是 L3 的基础——同型号设备有微小个体差异，正常 |
| **空压机排气温度** | 稳定在 85-90℃，离黄色线（100℃）有距离 | 为什么预警线不贴着正常值？昨晚踩了坑，见第四节 |
| **输送线电流** | 两台电机在 8A 左右 | 卡料时这个会突增，比其他指标早 |
| **异常事件明细** | 61 条记录，规则列有红(L1)/橙(L2)标记 | 点开任一行的 `判定依据` 列，看它说清了自己为什么报警 |
| **三级检测命中分布** | L1=29、L2=32、L3=0 | **L1 和 L2 数量相当**——这正是 L2 的价值证明（详见第三节） |

**注意**：时间范围要选 **Last 6 hours 或 Last 12 hours**，否则看不到昨晚的注入数据（15分钟窗口只有实时数据）。

---

## 二、监测设计说明书（15 分钟，重点）

打开 `docs/monitoring-design.md`。这份文档回答"为什么这么监测"，是**交付给客户看的那份**。

**重点读这几节**：

| 节 | 内容 | 为什么重要 |
|---|---|---|
| 2.2 各设备的监测点位置与理由 | 每个测点为什么选这里 | **这是"懂设备"的体现**，不是随便装个传感器 |
| 3 阈值依据（逐条溯源） | 每条阈值的标准出处 | 客户技术顾问会逐条追问 |
| **3.1 三个必须说清的边界** | 主轴为什么不套 ISO 20816-3 等 | ⭐ **这是专业度的分水岭** |
| **4 能力边界与盲区声明** | 明确写出做不到什么 | ⭐ **这比吹嘘能做什么更能建立信任** |
| 9 三个设计错误（真实记录） | 我踩的坑和修正过程 | ⭐ **最有教学价值的部分** |

---

## 三、三级检测的实测数据（20 分钟，核心）

这是本次重构最重要的成果。用命令行看数据：

### 3.1 看 L1 和 L2 各抓到了什么

```bash
cd D:\Develop\factory-ai-sentinel
D:\Develop\Python315\python.exe -c "
import sqlite3
c = sqlite3.connect('file:data/detector.db?mode=ro', uri=True)
print('=== 各规则抓到的设备/指标 ===')
for r in c.execute('SELECT rule, device_id, metric, COUNT(*) FROM events GROUP BY rule, device_id, metric ORDER BY rule, device_id'):
    print(f'  {r[0]} | {r[1]:9s} | {r[2]:15s} | {r[3]}条')
"
```

**要理解的对比**：

- **L1（29条）**：抓的是 `temperature_c` 超 70℃（主轴过热）+ `current_a` 超 13.2A（输送卡料）—— 都是**明显超线**的
- **L2（32条）**：抓的是 `vibration_mm_s` 从 1.8 → 3.8（+5.7~7.3σ），**但没超 4.5 预警线**—— 这是 L1 完全看不见的

**核心结论**：
> 昨晚实验证明：注入轴承磨损时，L1 振动报警 **0 条**，L2 报警 **12 条**。
> 这就是"分层检测"的意义——**不是 L2 比 L1 好，而是它们负责不同的事**。

### 3.2 看单条记录的可解释性

```bash
D:\Develop\Python315\python.exe -c "
import sqlite3
c = sqlite3.connect('file:data/detector.db?mode=ro', uri=True)
for r in c.execute('SELECT rule, device_id, metric, value, baseline, z, detail FROM events WHERE rule=\"L2\" LIMIT 3'):
    print(f'{r[0]} {r[1]} {r[2]}={r[3]:.2f}')
    print(f'  基线={r[4]} 偏离={r[5]}σ')
    print(f'  判定依据: {r[6]}')
    print()
"
```

**要理解**：每条记录都自带 `detail`，说明"我为什么判它是异常"。客户问"你凭什么报警"，直接指着这行回答。

---

## 四、三个设计错误（30 分钟，最有价值）

这三段都写在 `docs/monitoring-design.md` 第九节 + `docs/troubleshooting.md` 案例7-8。**建议按顺序读，体会"排障思维"**。

### 错误1：ISO 标准误用（两轮修正才找到根因）

**过程**：
1. 空压机正常振动 2.70，预警线设 2.8 → **25 秒误报 3 次**
2. 以为是阈值低了，改成 3.15 → **100 秒误报 11 次**（更糟）
3. 停下来重新审视：ISO 20816-3 评价的是**"轴承座"**，我们测的是**"设备壳体"** → 测量对象不符，标准根本不适用
4. 最终：L1 只保留 4.5 停机线，预警交给 L2 → **600 点 0 误报**

**要学的思维**：
> **连续两次调参都无效时，不要再调数字，要推翻假设检查前提。**

### 错误2：注入幅度设计错（实验方法问题）

**过程**：想验证"L2 能抓 L1 抓不到的"，但注入幅度设成 5.17，超过 L1 线 4.5 → 全被 L1 抓走，L2 一条没报。

**修正**：注入幅度改到 3.2-4.0（低于 4.5）→ L1 报 0 条、L2 报 12 条。

**要学的思维**：
> **实验设计和结论一样重要。** 验证 A 的时候，不能让 B 干扰。

### 错误3：双数据流交错（真实世界的坑）

**过程**：常驻管道跑着，另起一个注入进程 → 同一秒内数据交错：

```
15:45:24  正常  v=1.87
15:45:24  注入  v=6.39   ← streak=1
15:45:25  正常  v=1.45   ← streak归零！
```

去抖要求"连续3点"，交错后永远到不了 3 → 异常全部漏检。

**修正**：停掉常驻管道，单进程分阶段跑。

**要学的思维**：
> 这个坑**在真实场景同样存在**——如果一台设备有两个数据源（网关+直连），去抖逻辑会失效。
> **交付时必须确认现场只有一个数据源。**

---

## 五、知识库检索（15 分钟）

这是"经验传承"的载体。试试这些查询：

```bash
cd D:\Develop\factory-ai-sentinel

# 1. 新人看到"振动大"怎么办
D:\Develop\Python315\python.exe knowledge\search.py "振动大"

# 2. 空压机温度报警
D:\Develop\Python315\python.exe knowledge\search.py "排气温度高"

# 3. 按设备过滤
D:\Develop\Python315\python.exe knowledge\search.py "异常" --device vmc-001

# 4. 看全部条目
D:\Develop\Python315\python.exe knowledge\search.py --list

# 5. 统计
D:\Develop\Python315\python.exe knowledge\search.py --stats
```

**重点看**：
- 搜"振动大"能命中 **FM-02 转子不平衡、SOP-01 处置流程、FM-01 轴承缺陷** —— 这模拟了新人查资料的过程
- 打开 `knowledge/fault-modes/FM-04-机械松动.md`，看里面那张**"如何区分四种故障"的对照表** —— 这是把老师傅的判断逻辑变成可查的规则

**要理解的核心**：
> 知识库的价值不是"内容多全"（都是公开资料），而是**"建库的结构和流程可迁移"**。
> `knowledge/TEMPLATE-SPEC.md` 里那 7 步建库流程，换客户只换内容，流程不动。

---

## 六、值得你质疑我的地方

昨天你质疑得对，今天继续。以下是我认为**目前方案仍有问题**的地方，你看是否认同：

| 问题 | 我的判断 |
|---|---|
| **L3 至今没有真实触发过** | 因为三台机床的个体差异只有 1.27 倍，阈值设 1.4。**这算"防误报成功"还是"灵敏度不足"？** 真实场景需要标定 |
| **采样率 1Hz 是硬伤** | 只能做烈度分级，做不了任何频谱诊断。**客户如果问"能不能诊断轴承故障"，我们只能说不能** |
| **知识库内容偏通用** | 客户会说"这些我也能百度到"。价值必须锚定"建库过程"，不能吹内容 |
| **"经验传承"目前只是骨架** | 没有真实老师傅访谈、没有历史故障案例。**核心闭环（回填→积累）还没被真实使用验证过** |
| **组织层（角色/制度）还没做** | 系统有了，但"谁来看、谁来判、谁来填"没定。没有制度，系统会荒废 |

---

## 七、下一步该做什么（你定优先级）

| 选项 | 内容 | 价值 |
|---|---|---|
| **A** | 补完知识库内容（SOP-02/03、设备卡、案例库） | 让演示更完整 |
| **B** | 事件快照功能（异常时存前5分钟数据） | 复盘和案例库的基础 |
| **C** | **D9 AI 解读**（events → LLM 生成处置建议） | ⭐ 演示高潮点 |
| **D** | 组织层方案文档 | 让系统能真正落地运行 |
| **E** | D7 把 detector 纳入 docker-compose | 一键启动全栈 |

**我的建议是 C** —— 因为它是演示时最抓人的一环，而且能把你现有的 detector 输出（结构化异常）直接变成"人话"。但要先做 B（快照），否则 AI 没有上下文可分析。

---

## 附：本次交付的文件清单

```
config/equipment.yaml              # 单一可信源（6设备/6阈值/6注入/检测参数）
docs/monitoring-design.md          # 监测设计说明书（含3个错误记录）
docs/troubleshooting.md            # 排障笔记（8个案例）
knowledge/TEMPLATE-SPEC.md         # 知识库模板规范（可迁移资产）
knowledge/fault-modes/FM-01~08.md  # 8张故障模式卡
knowledge/sop/SOP-01,SOP-04.md     # 2份处置流程
knowledge/equipment/REF-ALARM-01   # 报警码参考表（占位）
knowledge/search.py                # 检索工具
sensor/sensor_simulator.py         # 重构：从配置读取，6设备
detector/detector.py               # 重构：三级检测+去抖+回填字段
consumer/consumer.py               # 扩展：型号/类别/注入类型
grafana/dashboards/factory-sentinel.json  # 9面板重建
```
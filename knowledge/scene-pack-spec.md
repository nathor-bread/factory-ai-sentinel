# 场景适配包（Scene Pack）· K4b 可插拔契约
# ============================================================
# 设计原则：换行业/换场景 = 换"场景适配包"（4 个文件），底层引擎（中游知识服务）零改动。
# 这是"骨架固定 + 行业包插拔"在工程上的落地形态。
#
# 目录约定（每个行业/场景一个包）：
#   knowledge/scene-packs/<行业名>/
#     1-materials-spec.yaml     # ① 资料需求与归理规则
#     2-metadata-mapping.yaml  # ② 业务元数据标签映射
#     3-agent-workflow.md      # ③ 场景 Agent 工作流
#     4-maintenance-rules.yaml # ④ 维护巡检规则
#
# 中游服务 kb_service.py 启动时读"当前激活的场景包"，
# 换行业 = 改 config 里的 active_scene_pack 指向 + 换包目录，代码不动。
# ============================================================

# ---------- 现有基线：机加工场景包（已验证"换行业零改代码"）----------
# kb-filter-config.yaml 就是场景包 ②"标签映射"的雏形（D1/D3/D4 取值表）
# 下面 4 个文件是它的"完整展开"，机加工包作为 K5 矿山迁移的模板参照。

## ① material-spec：资料需求与归理规则（维护 Agent "新行业资料规划" 的输入）
# 用途：进一个陌生行业，维护 Agent 先读这个，告诉你"建这个行业知识库需要哪些资料"
# 对应 6 步 SOP 第 1 步"调研"的自动化版（维护 Agent 的"资料规划"职能）
material-spec:
  - doc_category: 设备手册        # 设备制造商手册
    required: true
    归理规则: "按设备拆 FM 卡；每设备 ≥1 张 FM"
  - doc_category: 故障工单
    required: true
    归理规则: "按故障模式聚类 → CASE 卡；高频故障升 A 级"
  - doc_category: 老师傅访谈转写
    required: false
    归理规则: "隐性经验 → 补 FM 卡 confidence_note；可作 K4 经验节点"
  - doc_category: 工艺规程
    required: false
    归理规则: "SOP 卡来源；处置步骤结构化"
  缺口判定: "某设备类无 FM 卡 或 某高频指标无关键词 → 标缺口进维护待办"

## ② metadata-mapping：业务元数据标签映射（骨架键 D1/D3/D4 的取值表）
# = 现有 kb-filter-config.yaml 的角色（行业包 YAML）
# 换行业：整列替换 D1 设备类型 / D3 指标关键词 / D4 触发级 / ABCD 权重
metadata-mapping:
  D1_对象: "见 kb-filter-config.yaml（设备类型→device_id 清单）"
  D3_指标: "见 kb-filter-config.yaml（指标→关键词表）"
  D4_处置: "见 kb-filter-config.yaml（紧急度→排序权重）"
  ABCD_权重: "见 kb-filter-config.yaml（可信度→权重）"

## ③ agent-workflow：场景业务 Agent 工作流
# 用途：业务 Agent（L3）的"多轮决策"逻辑（B3 任务）
agent-workflow:
  触发: "detector 报 event（device+metric+rule+数值）"
  检索: "调 kb_service.search(query, 行业包) → 召回 top-5（骨架过滤+双时态）"
  决策: "召回置信度低 → 补查（顺藤摸瓜 related_fault_modes）→ 交叉验证 → 优先级路由"
  输出: "诊断 + SOP 引用 + 能力边界声明（confidence_note）+ 溯源（source）"
  多轮: "补查上限 2 轮；仍不足 → 回'知识库未覆盖'，不硬编"

## ④ maintenance-rules：维护巡检规则（维护 Agent 的"常新"职能）
maintenance-rules:
  - 巡检: "扫 events + ai_interpretations 统计：哪些卡高频命中（热知识）/ 哪些命中后误报（错误知识）"
    动作: "热知识 review_cycle_days 优先级↑；误报知识进 superseded_by 待办"
  - 巡检: "扫 valid_to < today 或 superseded_by 生效的卡 → 提示失效/取代"
    动作: "整理成待办，走 kb_service.ingest() 增量更新（新建取代卡 + 原卡填 valid_to）"
  - 巡检: "扫 material-spec 缺口（某设备类无卡 / 某指标无关键词）→ 提示补卡"
    动作: "进维护待办，人工确认后 ingest() 入库"
  新行业规划: "进新行业 → 读 material-spec → 输出'该行业需要哪些资料'清单 + 归理规则"
    note: "这是维护 Agent 的'资料规划师'职能，直接服务 K5 行业迁移"

# ============================================================
# 换行业操作（K5 矿山迁移示例）：
#   1. cp -r knowledge/scene-packs/机加工 knowledge/scene-packs/矿山
#   2. 改 4 个文件的取值（D1 矿山设备 / D3 井口分析·损失率关键词 / D4 / ABCD）
#   3. 维护 Agent 读 ① material-spec 输出"矿山需要哪些资料"
#   4. 归理矿山文档 → 按 ② 映射建卡 → 按 kb-ingest-protocol 入库
#   5. 业务 Agent 读 ③ 跑"矿山故障→诊断"
#   底层 kb_service.py 一行不改。
# ============================================================

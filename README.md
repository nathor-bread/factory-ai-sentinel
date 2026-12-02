# Factory AI Sentinel · 设备监测AI哨兵

> 模拟产线设备数据实时采集 + Grafana可视化 + AI异常解读的微型演示系统（M0演练项目）

## 项目简介

一句话：**模拟3台产线设备的温度/振动/电流数据，经MQTT采集入库，在Grafana看板实时展示，异常时由LLM自动生成解读与处置建议。**

## 系统架构

```
[模拟传感器 x3] --MQTT--> [EMQX消息代理] --> [消费者脚本] --> [SQLite]
                                                              |
                                     [Grafana看板] <----------+
                                                              |
                                     [LLM异常解读] <----------+
```

（占位图：M0完成后替换为draw.io正式架构图）

## 目录结构（随开发逐步补全）

```
factory-ai-sentinel/
├── sensor/        # 模拟传感器进程（D2）
├── consumer/      # MQTT订阅+入库脚本（D4）
├── anomaly/       # 异常检测+LLM解读（D8-D9）
├── docker-compose.yml  # 一键启动全部服务（D7）
└── docs/          # 架构图+部署手册（D13）
```

## 快速开始（D7后可用）

```bash
docker compose up
# 打开 http://localhost:3000 查看Grafana看板
```

## 状态

- [x] D1 环境准备（Docker Desktop + 仓库）
- [x] D2 模拟传感器
- [x] D3 MQTT链路（EMQX容器 + 发布管道，端到端联调通过）
- [x] D4 数据入库（消费者幂等写入 + QoS1去重 + 线程安全修复）
- [x] D5 Grafana看板（实时曲线 + 异常统计，六层排障记录见docs）
- [ ] D7 一键启动
- [ ] D9 AI异常解读
- [ ] D13 文档定稿
- [ ] D14 验收

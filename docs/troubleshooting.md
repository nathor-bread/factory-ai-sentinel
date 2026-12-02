# 排障笔记（Troubleshooting Log）

> 原则：每个问题记录「现象 → 取证 → 根因 → 修复 → 教训」。本文档全部来自真实项目过程，非教学案例。

## 案例1：Docker Desktop 报 "Virtual Machine Platform is not enabled"（D1，Windows侧）

- **现象**：安装完成、功能显示Enabled、Hypervisor在运行，Docker引擎仍拒绝启动。
- **取证链**：`Get-WindowsOptionalFeature` 确认功能已启用 → `HypervisorPresent=True` → `wsl --version` 发现WSL本体从未安装 → 安装WSL 3.0.5后仍报错 → 读 `com.docker.backend.exe.log` 确认真实报错仍是precondition失败 → 查 `C:\Windows\System32\vmcompute.exe` 不存在。
- **根因**：虚拟机平台功能处于"半安装损坏态"——注册表状态Enabled但核心服务文件缺失。
- **修复**：`dism /online /cleanup-image /restorehealth` 修复组件库 → 重启离线应用 → vmcompute.exe恢复 → 引擎15秒启动。
- **教训**：功能"已启用"≠组件完整；报错弹窗说的不一定是真凶，日志才是。

## 案例2：EMQX控制台端口18083绑定失败（D3，Windows保留端口）

- **现象**：`docker run -p 18083:18083` 报 port is already allocated。
- **取证**：`netsh int ipv4 show excludedportrange protocol=tcp` 发现17656-18155整段被Hyper-V动态保留。
- **修复**：改用 `-p 28083:18083` 映射。
- **教训**：Windows上部署任何服务前先查保留端口段；这是Windows+Docker环境的通用坑。

## 案例3：消费者写SQLite报 ProgrammingError（D4，线程安全）

- **现象**：端到端联调时消费者进程崩溃；离线单测全过。
- **根因**：paho-mqtt回调在独立线程触发，sqlite3连接默认禁止跨线程使用。
- **修复**：`check_same_thread=False` + `threading.Lock()` 串行化写入（commit ca96a5e）。
- **教训**：单测覆盖不了真实运行时的线程模型；"能跑的脚本"和"能交付的服务"的分界线就在这些细节。

## 案例4：数据库文件误提交进Git（D4，仓库卫生）

- **修复**：补 `.gitignore`（data/、*.log、__pycache__/、grafana/plugins/），`git rm --cached` 清出历史索引。
- **教训**：数据文件永远不进版本库；.gitignore应该在项目第一天就建。

## 案例5：Grafana看板 No data——六层根因（D5，本次最深的一次排障）

- **现象**：看板4个面板全部No data；数据确实在入库（3885行，3秒前还在写）。
- **逐层剥开**（每层都有取证）：
  1. **面板datasource.uid为空**——provisioning看板引用不到数据源 → 填入uid。
  2. **插件v4.0.10返回空帧疑似bug**——用Grafana 12对照容器实验，两个版本都空 → 排除版本因素。插件已降级v4.0.6并挂载本地目录（compose固化）。
  3. **后端键名是`queryText`不是`rawSql`**——读插件源码 `pkg/plugin/query.go` 确认；空查询被插件"成功执行"返回0帧，无报错（假象的根源）。
  4. **TIME列整数按秒解释**——源码 `time.Unix(intV, 0)`，`strftime('%s',ts)*1000` 会画到公元2187年 → 去掉×1000。
  5. **strftime返回TEXT，SQLite类型排序文本恒大于数字**——时间过滤 `CAST(strftime('%s',ts) AS INTEGER)`；该插件无`$__timeFilter`宏，官方写法是`$__from/$__to`（毫秒）÷1000。
  6. **前端编辑器字段是`rawQueryText`**——用户Inspect抓包发现浏览器发出的queryText=""；插件前端 `applyTemplateVariables` 在请求时用rawQueryText覆盖queryText，provisioned看板必须写rawQueryText字段 → 补齐后曲线渲染成功。
- **最终验证**：dev-001温度曲线1447点、15分钟窗口789行、异常注入剧本全通。
- **教训**：
  - API健康检查返回OK ≠ 查询链路可用（health检查和queryData是两条代码路径）。
  - 对照实验（换版本/换容器）是排除变量的最快手段。
  - 文档和报错都可能骗人，**读源码是最终裁判**。
  - 用户视角的Inspect（浏览器实际请求）比服务端日志更接近真相。

## 案例6：No data 的第一阶段误判（D5，认知偏差备忘）

- **现象**：首次No data时判断为"15分钟窗口过期"（确实部分正确），修完窗口问题后又回到No data。
- **教训**：一个现象可以有叠加的多个原因；"修复后仍复现"应立即推翻假设重新取证，而不是在旧假设上继续打补丁。

---
*项目：factory-ai-sentinel ｜ 记录日期：2026-12-02 ｜ 环境：Windows 11 + Docker Desktop 29.10.1 + WSL 3.0.5 + Grafana 12.2.0 + EMQX latest*

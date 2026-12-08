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

## 案例7：git 推送 TLS 握手失败（schannel vs openssl）

- **现象**：`git push` 报 `schannel: failed to receive handshake, SSL/TLS connection failed`；
  但同一代理端口用 `curl` 访问 `api.github.com` 返回 200（说明代理本身正常）。
- **取证**：`netstat -an | grep 7897` 确认代理端口在监听；`curl -x http://127.0.0.1:7897 https://api.github.com`
  返回 200；说明网络层通、只有 git 失败。
- **根因**：git 在 Windows 上默认使用 **schannel**（Windows 原生 SSL/TLS 实现），
  该后端与本地代理的 TLS 协商存在兼容问题。改用 **openssl** 后端后正常。
- **修复**：
  ```bash
  git -c http.proxy=http://127.0.0.1:7897 \
      -c https.proxy=http://127.0.0.1:7897 \
      -c http.sslBackend=openssl push origin main
  ```
  若要长期生效：`git config --global http.sslBackend openssl`
- **教训**：
  - "网络不通"要分三层看——**DNS / TCP连接 / TLS握手**。curl 通而 git 不通，问题在 TLS 层
  - Windows 上 git 的 SSL 后端是可切换的，schannel 在某些代理环境不稳定
  - 诊断顺序：先确认代理端口在听 → 再用 curl 验证代理能出网 → 最后怀疑客户端实现差异

## 案例8：误报源头不是算法，是测点定义与标准适用对象不符（本轮最有价值）

- **现象**：空压机正常运行，检测器 25 秒内报 3 次 L1 振动告警。
- **第一次误判**：以为是预警线设低，从 2.8 调到 3.15（C/D×0.7）→ **误报反而变成 100 秒 11 次**。
- **根因（两层）**：
  1. ISO 区域 B 的上界是"长期运行**合格线**"，不是"异常起点"。拿合格线上界当预警线，
     等于"设备处于 B 区上部就报警"——逻辑本身就错。
  2. 更深一层：**ISO 20816-3 评价对象是"轴承座/轴承台"，不是"设备壳体"**。
     螺杆空压机主机壳体振动含转子气流脉动与管路共振，量级天然更高。测点定义与标准对象不符。
- **修复**：L1 只保留 C/D=4.5 作停机线（硬红线），取消 L1 预警线；
  早期预警交给 L2 自身基线（±4σ）。验证：600 个指标点 **0 误报**。
- **教训**：
  - **引用标准前必须核对三个前提：测量对象、支撑类型、功率范围。** 缺一个就可能错用。
  - 阈值分两种职责：**绝对阈值做硬保护**（不灵敏但绝不出错），
    **相对基线做早期发现**（灵敏但只在"偏离自己"时报警）。**两者不能混为一谈。**
  - 误报连续两次调参都无效时，要**推翻假设重新审视前提**，而不是继续微调数字。

## 案例9：controller_sim.py 的 UnboundLocalError（v2.2 S2 软模拟）

- **现象**：`python controller/controller_sim.py --once` 报
  `UnboundLocalError: cannot access local variable 'key' where it is not associated with a value`。
- **根因**：在 `on_reading` 里，`key = (dev, metric)` 写在 `if value >= crit:` 分支里，
  但 `else: self._sustain[key] = 0` 在 `if` 外面引用了 `key`——
  若某行 `value < crit`（常见路径），`key` 从未被赋值，直接 NameError。
- **修复**：把 `key = (dev, metric)` 提到 `if/else` 之前，两分支共享。
- **教训**：
  - 在"分支内赋值、分支外使用"的写法里，任何一条路径都可能走到未赋值分支。
  - 写完后**必须跑一遍真实数据**，单测覆盖不了"if/else 两路都要走到"的边界。

## 案例10：SQLite ALTER TABLE 加列的幂等性（v2.2 S3 轴向测点）

- **现象**：`consumer.py` 的 SCHEMA 加 `axial_vibration_mm_s` 列，
  但 `data/factory.db` 是旧版本（已有 1608 条数据），`CREATE TABLE IF NOT EXISTS`
  不会给已有表加列——consumer 起来后写 `axial_vibration_mm_s` 报
  `sqlite3.OperationalError: table readings has no column named axial_vibration_mm_s`。
- **根因**：SQLite 的 `CREATE TABLE IF NOT EXISTS` 只在表不存在时建表，
  **不会**对已有表加新列。加列必须用 `ALTER TABLE ... ADD COLUMN`。
- **修复**：首次部署 v2.2 前，手动跑 `ALTER TABLE readings ADD COLUMN axial_vibration_mm_s REAL`；
  或在新项目（db 不存在）里让 `CREATE TABLE` 直接带新列。
- **教训**：
  - SQLite 没有"CREATE TABLE IF NOT EXISTS + ALTER"的自动升级机制。
  - 加列要区分"新库"（建表带新列）和"老库"（ALTER ADD）两条路径。
  - 本项目 factory.db 不进 git，每次清库重跑（`--reset-cursor`）可绕开；
    但交付客户时不能要求客户清库，要有"老库加列"的幂等脚本（M2 任务）。

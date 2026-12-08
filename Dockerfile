# 哨兵 Python 服务共用镜像：sensor / consumer / detector / controller_sim
#
# 构建：
#   docker build -t sentinel-py:latest .
# 使用：在 docker-compose.yml 里各 service 设 image: sentinel-py:latest + 不同 command。
#
# 注意：
# - 本机开发仍用 D:\Develop\Python315\python.exe 直接跑（不经容器）。
# - 容器里统一 Python 3.11-slim，体积小、paho-mqtt/PyYAML 有现成 wheel。
# - 不在此镜像里装 Grafana/EMQX，它们各自有官方镜像。

FROM python:3.11-slim

WORKDIR /app

# 装依赖（独立一层，requirements 不变则不重装）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝源码
COPY consumer/ ./consumer/
COPY detector/ ./detector/
COPY sensor/ ./sensor/
COPY controller/ ./controller/
COPY config/ ./config/

# 数据目录（factory.db / detector.db 由 host 挂载）
RUN mkdir -p /app/data

# 非 root 用户（可选；Windows 挂载卷权限有时需 root，先保留 root 便于 9p/DrvFs 兼容）
# USER sentinel

# 默认命令（被 compose 覆盖）
CMD ["python", "consumer/consumer.py", "--db", "/app/data/factory.db"]

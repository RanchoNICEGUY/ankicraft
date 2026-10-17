# Anki 智能卡片平台 — 后端镜像
FROM python:3.12-slim

# 避免生成 .pyc 文件、确保日志实时输出
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 先装依赖（利用 Docker 层缓存，改代码不用重装依赖）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝运行时源码。
#
# 🔴 这里刻意**不用** `COPY . .`（2026-09-23 改）：
#   1) 原来靠根 .dockerignore 排除 mailrelay/ 才能避免把邮件网关配置打进 web 镜像，
#      而 .dockerignore 里一旦排除 mailrelay/，同目录的 mailrelay 服务构建就会挂
#      （它的 build context 也是根目录）。两个需求直接冲突。
#   2) 改成显式 COPY 后两边解耦：web 镜像只拿自己需要的三个路径，
#      mailrelay/ 留在构建上下文里给 mailrelay 服务用，互不影响。
#   3) 顺带收益：镜像更小，scripts/ docs/ 等永远不会误入镜像。
#
# 运行时目录依赖（漏一个就启动即报错，务必保持一致）：
#   · main.py   —— FastAPI 入口
#   · app/      —— 全部服务层代码（模板库在 app/templates_repo.py，不是文件目录）
#   · static/   —— 前端与静态资源，main.py 按 STATIC_DIR 直接读盘
COPY main.py ./
COPY app ./app
COPY static ./static

# 数据目录（SQLite 落盘位置，实际由 compose 挂 volume 覆盖）
RUN mkdir -p /app/data

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

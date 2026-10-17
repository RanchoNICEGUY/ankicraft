# mail-relay — IMAP 邮件转发网关
#
# 与 web 服务完全隔离：这是一个长驻 IMAP IDLE 监听进程，
# 不依赖 FastAPI，也不参与平台自身的业务推送。
#
# 注意：mailrelay.py 只用 Python 标准库，无需安装任何第三方包。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MAILRELAY_CONFIG=/app/mailrelay/config.json \
    MAILRELAY_STATE=/app/data/mailrelay-state.json \
    MAILRELAY_LOG=/app/data/mailrelay.log

WORKDIR /app/mailrelay

# 仅拷贝两个文件，镜像极小
COPY mailrelay/mailrelay.py ./mailrelay.py
COPY mailrelay/config.json ./config.json

# 状态与日志落盘目录（由 compose 挂 volume 持久化）
RUN mkdir -p /app/data

# 常驻 IDLE 监听
CMD ["python", "mailrelay.py", "--daemon"]

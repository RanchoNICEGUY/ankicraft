"""
内存日志环形缓冲：给管理后台提供「服务器实时日志」。

设计：
- 一个 1000 条上限的 deque，进程内共享。
- 通过给 root logger 挂一个 Handler，把应用日志（含 uvicorn 访问日志）捕获进来。
- 同时提供 push() 供业务代码手动写关键事件。
- 前端轮询 /api/admin/logs?after=<id> 增量拉取。

注意：只存内存，容器重启清空——这是「实时日志」的定位，不是审计日志。
"""
import collections
import logging
import threading
import time

_MAX = 1000

_lines = collections.deque(maxlen=_MAX)
_lock = threading.Lock()
_seq = 0


def push(level: str, message: str, source: str = "app") -> None:
    """写入一条日志。"""
    global _seq
    with _lock:
        _seq += 1
        _lines.append({
            "id": _seq,
            "ts": int(time.time()),
            "level": (level or "INFO").upper()[:8],
            "source": source,
            "message": str(message)[:600],
        })


def since(after_id: int = 0, limit: int = 200) -> list:
    """取 id 大于 after_id 的日志（增量）。"""
    with _lock:
        if after_id <= 0:
            items = list(_lines)[-limit:]
        else:
            items = [x for x in _lines if x["id"] > after_id][:limit]
    return items


def latest_id() -> int:
    with _lock:
        return _seq


def snapshot(limit: int = 200) -> list:
    """取最近 N 条（全量快照）。"""
    return since(0, limit)


class RingHandler(logging.Handler):
    """把 logging 记录灌进环形缓冲。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            src = record.name or "log"
            # 精简 uvicorn 的冗长 logger 名
            src = src.replace("uvicorn.", "").replace("uvicorn", "server")
            push(record.levelname, msg, src)
        except Exception:
            pass


def install_log_capture(level: int = logging.INFO) -> None:
    """把 RingHandler 挂到 root logger（幂等，重复调用不会重复挂）。"""
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, RingHandler):
            return
    handler = RingHandler()
    handler.setLevel(level)
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)

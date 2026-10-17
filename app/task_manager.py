"""
后台任务生命周期与断线恢复管理器 (Task State Manager)

核心作用：
1. 将长耗时制卡任务从脆弱的 HTTP/SSE 连接中解耦出来。
2. 即使客户端网络抖动、移动端息屏切后台导致 SSE 连接中断，
   后台 Worker 依然安全完成提炼、词典注入、质检及积分结算。
3. 提供 GET /api/generate/task/{task_id} 供客户端进行短轮询接管与重连取卡。
4. 内存级线程安全管理，带 TTL (30分钟) 自动垃圾回收，防止内存泄漏。

B-01（任务持久化）：内存任务表在进程重启后清空，导致「刷新恢复」遇到
服务器重启就失效。这里把任务（尤其 mark_done 后的最终结果）额外落盘到
SQLite，重启后 /api/generate/task/{id} 仍能从库里把已完成的卡捞回来。

落库策略（平衡实时性与写入开销）：
- create_task：插一行初始记录（含 task_id / 身份信息），便于审计与 upsert。
- update_progress：只在内存更新，**不落库**——进度事件高频，落库既无意义
  又会造成 WAL 热写争用；恢复只需要「最终完成态」。
- mark_done / mark_error：upsert 全量结果到库（cards/quality/deck_title/...）。
这样「刷新恢复 / 重启恢复」拿到的永远是已完成的可恢复结果。
"""

import time
import uuid
import json
import threading
import logging
from typing import Dict, Any, Optional

logger = logging.getLogger("ankicraft.task_manager")

# 任务保留时间（30分钟）
TASK_TTL_SECONDS = 1800

# 数据库落库开关（测试可关，避免污染；默认开）
_PERSIST_ENABLED = True
_SCHEMA_READY = False
_SCHEMA_LOCK = threading.Lock()


def set_persist(enabled: bool):
    """测试或特殊部署可关闭持久化（仅影响落库，不影响内存路径）。"""
    global _PERSIST_ENABLED
    _PERSIST_ENABLED = bool(enabled)


class GenerationTask:
    def __init__(self, task_id: str, user_email: Optional[str], is_anon: bool, reserve: float, ip: str = "", fp: str = ""):
        self.task_id = task_id
        self.user_email = user_email
        self.is_anon = is_anon
        self.reserve = reserve
        self.ip = ip
        self.fp = fp
        self.status = "running"  # "running" | "done" | "error"
        self.percent = 0
        self.message = "任务已创建，正在调度..."
        self.pilot = None
        self.workers = {}  # {worker_id: {"title": ..., "cards_count": ..., "status": ...}}
        self.cards = []
        self.quality = None
        self.deck_title = ""
        self.quota = None
        self.cost = 0
        self.tokens = 0
        self.error = None
        self.created_at = time.time()
        self.updated_at = time.time()
        self.settled = False  # 是否已完成最终结算（防止重复结算/退款）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "percent": self.percent,
            "message": self.message,
            "pilot": self.pilot,
            "workers": list(self.workers.values()),
            "cards_count": len(self.cards),
            "cards": self.cards if self.status == "done" else [],
            "quality": self.quality,
            "deck_title": self.deck_title,
            "quota": self.quota,
            "cost": self.cost,
            "tokens": self.tokens,
            "anon": self.is_anon,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class TaskManager:
    def __init__(self):
        self._tasks: Dict[str, GenerationTask] = {}
        self._lock = threading.Lock()

    # ---------- 数据库持久化（B-01） ----------

    def init_db(self):
        """建表 + 清过期行。幂等，可重复调用。"""
        global _SCHEMA_READY
        if not _PERSIST_ENABLED:
            return
        with _SCHEMA_LOCK:
            if _SCHEMA_READY:
                return
            try:
                from app import config
                conn = config.connect_db()
                try:
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS generation_tasks (
                            task_id    TEXT PRIMARY KEY,
                            user_email TEXT,
                            is_anon    INTEGER NOT NULL DEFAULT 0,
                            reserve    REAL NOT NULL DEFAULT 0,
                            ip         TEXT,
                            fp         TEXT,
                            status     TEXT NOT NULL DEFAULT 'running',
                            percent    INTEGER NOT NULL DEFAULT 0,
                            message    TEXT,
                            pilot      TEXT,
                            workers    TEXT,
                            cards      TEXT,
                            quality    TEXT,
                            deck_title TEXT,
                            quota      REAL,
                            cost       REAL NOT NULL DEFAULT 0,
                            tokens     REAL NOT NULL DEFAULT 0,
                            error      TEXT,
                            created_at REAL NOT NULL,
                            updated_at REAL NOT NULL
                        )
                    """)
                    conn.commit()
                finally:
                    conn.close()
                # 启动清一轮过期行，避免表无限增长
                self._purge_expired_db()
                _SCHEMA_READY = True
                logger.info("generation_tasks 表就绪（B-01 持久化已启用）")
            except Exception as e:
                logger.warning("generation_tasks 建表失败，持久化降级为内存模式: %s", e)

    def _persist(self, task: GenerationTask):
        """把任务全量 upsert 到库（仅 _PERSIST_ENABLED 时）。失败静默降级。"""
        if not _PERSIST_ENABLED or not _SCHEMA_READY:
            return
        try:
            from app import config
            conn = config.connect_db()
            try:
                conn.execute(
                    """
                    INSERT INTO generation_tasks (
                        task_id, user_email, is_anon, reserve, ip, fp,
                        status, percent, message, pilot, workers, cards,
                        quality, deck_title, quota, cost, tokens, error,
                        created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        status=excluded.status, percent=excluded.percent,
                        message=excluded.message, pilot=excluded.pilot,
                        workers=excluded.workers, cards=excluded.cards,
                        quality=excluded.quality, deck_title=excluded.deck_title,
                        quota=excluded.quota, cost=excluded.cost,
                        tokens=excluded.tokens, error=excluded.error,
                        updated_at=excluded.updated_at
                    """,
                    (
                        task.task_id, task.user_email, int(task.is_anon), task.reserve,
                        task.ip, task.fp, task.status, int(task.percent), task.message,
                        json.dumps(task.pilot, ensure_ascii=False) if task.pilot is not None else None,
                        json.dumps(task.workers, ensure_ascii=False) if task.workers else None,
                        json.dumps(task.cards, ensure_ascii=False) if task.cards else None,
                        json.dumps(task.quality, ensure_ascii=False) if task.quality is not None else None,
                        task.deck_title, task.quota, task.cost, task.tokens,
                        task.error, task.created_at, task.updated_at,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning("任务落库失败（降级内存）task=%s: %s", task.task_id, e)

    def _load_from_db(self, task_id: str) -> Optional[GenerationTask]:
        """内存未命中时，从库重建 GenerationTask。库里没有则返回 None。"""
        if not _PERSIST_ENABLED or not _SCHEMA_READY:
            return None
        try:
            from app import config
            conn = config.connect_db()
            try:
                row = conn.execute(
                    "SELECT * FROM generation_tasks WHERE task_id=?", (task_id,)
                ).fetchone()
            finally:
                conn.close()
            if not row:
                return None

            t = GenerationTask(
                task_id=row["task_id"],
                user_email=row["user_email"],
                is_anon=bool(row["is_anon"]),
                reserve=row["reserve"] or 0.0,
                ip=row["ip"] or "",
                fp=row["fp"] or "",
            )
            t.status = row["status"] or "running"
            t.percent = int(row["percent"] or 0)
            t.message = row["message"] or ""
            t.pilot = json.loads(row["pilot"]) if row["pilot"] else None
            t.workers = json.loads(row["workers"]) if row["workers"] else {}
            t.cards = json.loads(row["cards"]) if row["cards"] else []
            t.quality = json.loads(row["quality"]) if row["quality"] else None
            t.deck_title = row["deck_title"] or ""
            t.quota = row["quota"]
            t.cost = row["cost"] or 0.0
            t.tokens = row["tokens"] or 0.0
            t.error = row["error"]
            t.created_at = row["created_at"] or time.time()
            t.updated_at = row["updated_at"] or time.time()
            t.settled = (t.status == "done")
            return t
        except Exception as e:
            logger.warning("从库加载任务失败 task=%s: %s", task_id, e)
            return None

    def _purge_expired_db(self):
        """清掉超过 TTL 的库行（启动与 mark_* 时顺手做，避免无限增长）。"""
        if not _PERSIST_ENABLED or not _SCHEMA_READY:
            return
        try:
            from app import config
            cutoff = time.time() - TASK_TTL_SECONDS
            conn = config.connect_db()
            try:
                conn.execute(
                    "DELETE FROM generation_tasks WHERE updated_at < ?", (cutoff,)
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    # ---------- 内存任务管理 ----------

    def generate_task_id(self) -> str:
        return f"task_{uuid.uuid4().hex[:12]}"

    def _cleanup_expired_locked(self):
        now = time.time()
        expired_ids = [
            tid for tid, t in self._tasks.items()
            if now - t.updated_at > TASK_TTL_SECONDS
        ]
        for tid in expired_ids:
            self._tasks.pop(tid, None)

    def create_task(self, task_id: Optional[str], user_email: Optional[str], is_anon: bool, reserve: float, ip: str = "", fp: str = "") -> GenerationTask:
        with self._lock:
            self._cleanup_expired_locked()
            tid = task_id or self.generate_task_id()
            task = GenerationTask(
                task_id=tid,
                user_email=user_email,
                is_anon=is_anon,
                reserve=reserve,
                ip=ip,
                fp=fp,
            )
            self._tasks[tid] = task
            self._persist(task)  # 初始行，便于 upsert 与审计
            return task

    def get_task(self, task_id: str) -> Optional[GenerationTask]:
        with self._lock:
            self._cleanup_expired_locked()
            t = self._tasks.get(task_id)
            if t:
                return t
        # 内存未命中：回退到库（B-01）——重启后已完成的任务仍能恢复
        return self._load_from_db(task_id)

    def update_progress(self, task_id: str, percent: int, message: str, pilot: dict = None, worker_event: dict = None):
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            task.percent = percent
            task.message = message
            task.updated_at = time.time()
            if pilot:
                task.pilot = pilot
                if "workers" in pilot:
                    for w in pilot["workers"]:
                        task.workers[w["id"]] = {
                            "id": w["id"],
                            "title": w["title"],
                            "cards_count": 0,
                            "status": "running",
                        }
            if worker_event:
                wid = worker_event.get("worker_id")
                if wid in task.workers:
                    task.workers[wid]["cards_count"] = worker_event.get("cards_count", 0)
                    task.workers[wid]["status"] = "done"
        # 进度更新不落库（见模块头注释），仅内存。

    def mark_done(self, task_id: str, cards: list, total_tokens: int, deck_title: str, quality: dict, quota: Optional[float], cost: float):
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                # 内存已被 TTL 清掉（极端长任务）：从库重建再标记
                task = self._load_from_db(task_id)
                if task:
                    self._tasks[task_id] = task
                else:
                    # 兜底：内存库都没有，造一个临时对象直接落库
                    task = GenerationTask(
                        task_id=task_id, user_email=None, is_anon=False, reserve=0.0
                    )
                    self._tasks[task_id] = task
            task.status = "done"
            task.percent = 100
            task.message = f"并发制卡全部完成！共提炼 {len(cards)} 张高质量卡片"
            task.cards = cards
            task.tokens = total_tokens
            task.deck_title = deck_title
            task.quality = quality
            task.quota = quota
            task.cost = cost
            task.settled = True
            task.updated_at = time.time()
        # 落库（B-01）：刷新恢复 / 重启恢复的数据源
        self._persist(task)

    def mark_error(self, task_id: str, error_msg: str):
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                task = self._load_from_db(task_id)
                if task:
                    self._tasks[task_id] = task
                else:
                    task = GenerationTask(
                        task_id=task_id, user_email=None, is_anon=False, reserve=0.0
                    )
                    self._tasks[task_id] = task
            task.status = "error"
            task.error = error_msg
            task.message = f"生成失败：{error_msg}"
            task.settled = True
            task.updated_at = time.time()
        self._persist(task)


# 全局单例
task_manager = TaskManager()

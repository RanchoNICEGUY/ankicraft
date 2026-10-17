#!/usr/bin/env python3
"""
B-01 任务持久化单元测试：重启后刷新恢复仍能捞回已完成的卡。

验证目标：
1. mark_done 后任务（含 cards/quality/deck_title/quota/cost）写入 SQLite。
2. 清空内存任务表（模拟进程重启）后，get_task(task_id) 仍能从库重建，
   且 to_dict() 的 cards/status 与落库时一致。
3. 未完成的 running 任务不返回 cards（to_dict 只对 done 返回 cards）。
4. get_task 查不到时返回 None（不抛异常）。

隔离：用 DATABASE_PATH 指向临时库，绝不碰真实业务库。
跑法：.venv/bin/python scripts/test_task_persist.py
"""
import os
import sys
import time
import tempfile

# 必须在 import config / task_manager 之前设好，config.connect_db() 才读得到
_TMP_DB = os.path.join(tempfile.gettempdir(), f"b01_test_{int(time.time()*1000)}.db")
os.environ["DATABASE_PATH"] = _TMP_DB

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.task_manager as tm

pass_n = 0
fail_n = 0
failures = []


def check(name, cond, detail=""):
    global pass_n, fail_n
    if cond:
        pass_n += 1
        print(f"  PASS  {name}" + (f"  {detail}" if detail else ""))
    else:
        fail_n += 1
        failures.append(name)
        print(f"  FAIL  {name}" + (f"  {detail}" if detail else ""))


def main():
    print("== B-01 任务持久化测试 ==")
    # 重置 schema 就绪标记，强制建表（同进程复用全局单例时需手动清）
    tm._SCHEMA_READY = False
    tm.set_persist(True)
    tm.task_manager.init_db()

    mgr = tm.task_manager
    tid = "task_b01_persist_test"

    # 1. 创建并标记完成
    task = mgr.create_task(tid, "b01@example.com", False, 100.0, ip="1.2.3.4", fp="fp-x")
    cards = [
        {"front": "apple", "back": "苹果"},
        {"front": "banana", "back": "香蕉"},
        {"front": "cherry", "back": "樱桃"},
    ]
    mgr.mark_done(tid, cards, 120, "测试词汇", {"ok": True}, 97.0, 3.0)

    # 2. 模拟进程重启：清空内存任务表
    mgr._tasks.clear()

    # 3. 从库恢复
    recovered = mgr.get_task(tid)
    check("重启后 get_task 仍能找到任务", recovered is not None)
    if recovered:
        d = recovered.to_dict()
        check("恢复出的 status=done", d["status"] == "done", f"status={d['status']}")
        check("恢复出的 cards 数量一致（3 张）", len(d["cards"]) == 3, f"len={len(d['cards'])}")
        check("恢复出的首卡正面正确", d["cards"][0]["front"] == "apple")
        check("恢复出 deck_title", d["deck_title"] == "测试词汇", f"deck={d['deck_title']}")
        check("恢复出 quota=97.0", d["quota"] == 97.0, f"quota={d['quota']}")
        check("恢复出 cost=3.0", d["cost"] == 3.0, f"cost={d['cost']}")
        check("恢复出 anon=False", d["anon"] is False)
        check("恢复出 quality 非空", d["quality"] is not None)

    # 4. running 任务不返回 cards
    tid2 = "task_b01_running"
    mgr.create_task(tid2, None, True, 0.0)
    mgr._tasks.clear()
    running = mgr.get_task(tid2)
    if running:
        check("running 任务恢复后不返回 cards", running.to_dict()["cards"] == [],
              f"cards={running.to_dict()['cards']}")
        check("running 任务 status=running", running.to_dict()["status"] == "running")
    else:
        check("running 任务恢复后不返回 cards", False, "未找到 running 任务（异常）")

    # 5. 不存在的任务返回 None
    none_task = mgr.get_task("task_does_not_exist_xyz")
    check("不存在的任务返回 None（不抛异常）", none_task is None)

    # 清理临时库
    try:
        if os.path.exists(_TMP_DB):
            os.remove(_TMP_DB)
        for suffix in ("", "-wal", "-shm"):
            p = _TMP_DB + suffix
            if os.path.exists(p):
                os.remove(p)
    except Exception:
        pass

    print(f"\n结果: {pass_n} 通过, {fail_n} 失败")
    if failures:
        print("失败项:")
        for f in failures:
            print("  - " + f)
    sys.exit(1 if fail_n else 0)


if __name__ == "__main__":
    main()

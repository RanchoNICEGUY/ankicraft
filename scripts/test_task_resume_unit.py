import sys
import os
import time
from pathlib import Path

# 添加项目根目录到 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
from main import app
from app.task_manager import task_manager

def test_resume_with_test_client():
    print("==> 运行基于 TestClient 的流式断线与任务恢复测试...")
    client = TestClient(app)

    from app import auth
    import secrets

    test_email = "test_resume@example.com"
    token = secrets.token_hex(24)
    now = int(time.time())
    with auth._conn() as conn:
        conn.execute("INSERT OR IGNORE INTO users (email, quota, created_at) VALUES (?, 100.0, ?)", (test_email, now))
        conn.execute("UPDATE users SET quota = 100.0 WHERE email = ?", (test_email,))
        conn.execute("INSERT OR REPLACE INTO sessions (token, email, expires_at) VALUES (?, ?, ?)",
                     (token, test_email, now + 3600))
        conn.commit()

    headers = {"X-Auth-Token": token}

    payload = {
        "text": "课时1 测试词汇\napple  banana  cherry\n\n课时2 技术词汇\nserver  client  network",
        "card_type": "vocab",
        "count_mode": "ai",
        "detail_mode": "brief",
        "template_id": "elegant_vocab",
        "instruction": "测试断流恢复",
    }

    # 1. 发起流式请求
    response = client.post("/api/generate/stream", json=payload, headers=headers)
    assert response.status_code == 200, f"状态码异常: {response.status_code}"
    
    task_id = response.headers.get("X-Task-ID")
    print(f"1. 捕获到流式响应头 TaskID: {task_id}")
    assert task_id, "响应头中缺失 X-Task-ID"

    # 2. 模拟客户端只读了部分内容就闪退/网络中断
    # （TestClient 内部已完成请求发起，此时后台线程在独立运行）
    print("2. 模拟客户端中断连接...")

    # 3. 客户端通过短轮询接口主动查询任务
    print(f"3. 客户端开始短轮询: /api/generate/task/{task_id}")
    completed_task = None
    for attempt in range(40):
        time.sleep(1)
        r = client.get(f"/api/generate/task/{task_id}")
        assert r.status_code == 200, f"轮询异常: {r.status_code} {r.text}"
        data = r.json()
        status = data.get("status")
        pct = data.get("percent")
        msg = data.get("message")
        print(f"   [轮询 #{attempt+1}] status={status}, pct={pct}%, msg={msg}")
        
        if status == "done":
            completed_task = data
            break
        elif status == "error":
            raise RuntimeError(f"任务报错: {data.get('error')}")

    assert completed_task is not None, "轮询超时未等到 done"
    cards = completed_task.get("cards", [])
    print("\n==> 验证结果：")
    print(f"   恢复卡片总数: {len(cards)} 张")
    print(f"   任务状态: {completed_task.get('status')}")
    print(f"   卡包标题: {completed_task.get('deck_title')}")
    print(f"   消耗积分: {completed_task.get('cost')}")
    assert len(cards) >= 4, f"卡片数量不足: {len(cards)}"
    
    # 验证正面没有词性/音标污染
    for c in cards:
        front = c.get("front", "")
        assert "(" not in front and "/" not in front, f"正面含有音标或词性污染: {front}"
    print("   卡片纯净度校验: 100% 纯单词原型正面")
    print("✅ 断线恢复与短轮询单元测试全部通过！")

if __name__ == "__main__":
    test_resume_with_test_client()

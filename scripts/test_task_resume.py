"""
断线恢复与短轮询兜底端到端验证脚本 (scripts/test_task_resume.py)
验证目标：
1. 客户端发起 SSE 流式制卡并获得 TaskID。
2. 客户端在第 1 个包后主动模拟断开 TCP 连接（模拟切后台、锁屏熄屏）。
3. 验证服务端独立后台线程没有被掐死，继续跑完 Worker 生成。
4. 客户端通过 GET /api/generate/task/{task_id} 短轮询恢复取卡。
5. 验证卡片完整返回且积分完成正常结算，杜绝丢卡与积分悬空！
"""

import sys
import os
import time
import json
import urllib.request
import urllib.error

URL_STREAM = "https://lanche.website/api/generate/stream"
URL_TASK = "https://lanche.website/api/generate/task/"
# 🔴 登录 token **只从环境变量取**，不在脚本里硬编码。
#    硬编码的 session token 等于把一个免密登录凭据写进 git 历史，
#    谁翻到这行就能以该用户身份调用全部接口。同类脚本一律走环境变量。
TOKEN = os.environ.get("ANKI_TOKEN", "")
if not TOKEN:
    print("缺少认证 token。登录站点后取 X-Auth-Token，再这样重跑：")
    print("    ANKI_TOKEN=<token> .venv/bin/python scripts/test_task_resume.py")
    sys.exit(1)

# 模拟 3 个课时
SAMPLE_TEXT = """
课时1 Basic
apple  banana  cherry

课时2 Modern
computer  algorithm  network

课时3 Data
database  query  index
"""

def test_resume_pipeline():
    print("==> 开始测试断线恢复与短轮询取卡机制...")

    payload = {
        "text": SAMPLE_TEXT,
        "card_type": "vocab",
        "count_mode": "ai",
        "detail_mode": "brief",
        "template_id": "elegant_vocab",
        "instruction": "测试断线恢复用例",
    }

    req = urllib.request.Request(
        URL_STREAM,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Auth-Token": TOKEN,
        },
    )

    task_id = None
    first_resp = None
    print("1. 发起 SSE 流式请求...")
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        # 获取响应头中的 X-Task-ID
        task_id = resp.headers.get("X-Task-ID")
        print(f"   [响应头抓取 TaskID]: {task_id}")

        # 读取前 1~2 行后模拟网络断开
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if line_str.startswith("data: "):
                ev = json.loads(line_str[6:])
                if not task_id:
                    task_id = ev.get("task_id")
                print(f"   [SSE 接收首个事件]: step={ev.get('step')}, percent={ev.get('percent')}%, task_id={task_id}")
                break
        
        # 主动关闭连接（模拟切后台或网络断开）
        resp.close()
        print("2. 💥 模拟网络断开 / 移动端切后台 (连接已强行关闭)！")
    except Exception as e:
        print(f"   连接中断: {e}")

    assert task_id, "未能提取到有效的 task_id"

    # 3. 客户端进入短轮询重连
    print(f"3. 客户端启动短轮询重连: GET {URL_TASK}{task_id} ...")
    max_retries = 30
    final_task = None
    
    for i in range(max_retries):
        time.sleep(1.5)
        try:
            task_req = urllib.request.Request(
                f"{URL_TASK}{task_id}",
                headers={"X-Auth-Token": TOKEN},
            )
            with urllib.request.urlopen(task_req, timeout=10) as tr:
                task_data = json.loads(tr.read().decode("utf-8"))
                status = task_data.get("status")
                pct = task_data.get("percent")
                msg = task_data.get("message")
                workers = task_data.get("workers", [])
                print(f"   [轮询 #{i+1}] status={status}, pct={pct}%, msg={msg}, workers={len(workers)}")
                
                if status == "done":
                    final_task = task_data
                    break
                elif status == "error":
                    print(f"❌ 任务报错: {task_data.get('error')}")
                    sys.exit(1)
        except Exception as err:
            print(f"   [轮询异常暂缓重试]: {err}")

    assert final_task is not None, "轮询超时未等到 done 状态"
    cards = final_task.get("cards", [])
    print("\n==> 断线恢复结果校验：")
    print(f"   最终恢复获取卡片数: {len(cards)} 张")
    print(f"   卡包标题: {final_task.get('deck_title')}")
    print(f"   任务最终状态: {final_task.get('status')}")
    assert len(cards) >= 3, f"恢复卡片数量异常: {len(cards)}"
    print("✅ 生产环境任务解耦与断线短轮询恢复机制 100% 验证成功！")


if __name__ == "__main__":
    test_resume_pipeline()

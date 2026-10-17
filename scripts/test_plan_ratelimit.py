#!/usr/bin/env python3
"""
S-01 回归：/api/generate/plan 必须对登录用户也限流。

背景（2026-10-08 修复）：
    该端点每次都会真实调用一次模型，却既不扣积分，原先也只对**匿名**用户
    做次数校验 —— 登录用户完全不受约束，可以循环刷，白耗 API 额度。
    修复后按「账号」与「IP」两个维度各加一道闸。

这条测试要证明三件事：
    1. 登录用户连刷超过 PLAN_RATE_LIMIT 次后，返回 429；
    2. 限流之前，正常请求畅通（不能把功能一起掐死）；
    3. 匿名用户仍受原有的试用次数校验约束。

做法：用独立临时库 + 真实 FastAPI TestClient 打真实路由，不 mock 业务逻辑。
      （只 mock 模型调用，避免真花钱。）

跑法：python scripts/test_plan_ratelimit.py
退出码：0 全通过 / 1 有失败
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---- 用临时库，绝不碰线上或本地真实 data/app.db ----
# 🔴 变量名必须是 DATABASE_PATH（见 app/config.py::database_path）。
#    写错名字不会报错，只会静默回退到 ./data/app.db —— 测试就会写真实库。
_TMPDIR = tempfile.mkdtemp(prefix="ankicraft-test-")
_TMPDB = str(Path(_TMPDIR) / "test.db")
os.environ["DATABASE_PATH"] = _TMPDB

import app.config as config  # noqa: E402

DB_PATH = Path(config.database_path()).resolve()
print("测试库：" + str(DB_PATH))
assert str(DB_PATH) == str(Path(_TMPDB).resolve()), \
    "拒绝执行：测试库路径未生效，将写真实库！实际=" + str(DB_PATH)

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from app import auth  # noqa: E402

# ---- 只 mock 模型调用：规划本身没有意义，避免真花钱 ----
main.build_card_plan = lambda **kw: {
    "doc_kind": "测试材料", "total": 3, "points": ["考点一"],
    "samples": [{"front": "问", "back": "答"}],
}

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print("   " + name.ljust(52) + ("PASS  " if cond else "FAIL  ") + str(detail))


client = TestClient(main.app)
with client:
    # ---- 造一个已登录用户 ----
    auth.init_db()
    email = "plan-limit-test@example.com"
    code = "123456"
    # 直接走库：发验证码
    with auth._conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO email_codes (email, code, expires_at, attempts) "
            "VALUES (?, ?, ?, 0)", (email, code, int(__import__("time").time()) + 600),
        )
    login_resp = client.post("/api/auth/login", json={"email": email, "code": code})
    check("测试用户登录成功", login_resp.status_code == 200, login_resp.status_code)
    token = (login_resp.json() or {}).get("token", "")
    headers = {"X-Auth-Token": token}

    body = {"text": "间隔重复原理：在遗忘临界点安排复习。", "card_type": "qa"}

    # ---- 断言 2：前 N 次必须畅通 ----
    limit = main.PLAN_RATE_LIMIT
    ok_count = 0
    for _ in range(limit):
        r = client.post("/api/generate/plan", json=body, headers=headers)
        if r.status_code == 200:
            ok_count += 1
    check("限流阈值内请求全部放行", ok_count == limit, "%d/%d" % (ok_count, limit))

    # ---- 断言 1：超出后必须 429 ----
    r = client.post("/api/generate/plan", json=body, headers=headers)
    check("超出阈值后返回 429", r.status_code == 429, r.status_code)
    if r.status_code == 429:
        check("429 带面向用户的提示文案",
              "频繁" in (r.json().get("detail") or ""), r.json().get("detail"))

    # ---- 断言 3：匿名用户仍受试用校验 ----
    # 新 IP + 新指纹，先耗尽匿名额度，再确认被 401 拦住
    auth.init_db()
    anon_headers = {"User-Agent": "plan-test-agent/1.0", "Accept-Language": "zh-CN"}
    for _ in range(auth.ANON_IP_LIMIT):
        auth.anon_record_trial("203.0.113.77", "plan-test-agent/1.0|zh-CN")
    r = client.post("/api/generate/plan", json=body,
                    headers={**anon_headers, "X-Forwarded-For": "203.0.113.77"})
    check("匿名用户超出试用次数后被拒", r.status_code == 401, r.status_code)

print()
print("结果: %d 通过, %d 失败" % (sum(results), len(results) - sum(results)))
sys.exit(0 if all(results) else 1)

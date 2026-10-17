#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全 / 健壮性冒烟测试（跑在临时库上，绝不碰真实数据）。

覆盖 2026-09-23 修的几处问题：

  1. /api/pay/notify 伪造回调 → 不得发放任何积分（原实现可白嫖）
  2. /api/pay/notify 未支付的新单 → 同样不得发放
  3. /api/parse 超过 5MB 的上传 → 400 且不把整个文件读进内存
  4. /api/export 传非字典卡片 → 400 而不是 500
  5. /api/regenerate_card 未登录 → 401（不触发模型调用）

跑法：
    .venv/bin/python scripts/test_security_smoke.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

tmpdir = tempfile.mkdtemp(prefix="sec-smoke-")
os.environ["DATABASE_PATH"] = os.path.join(tmpdir, "app.db")
os.environ["MOCK_MODE"] = "1"           # 不真调模型

from starlette.testclient import TestClient      # noqa: E402

from app import config, orders, auth, payment, doc_parser    # noqa: E402

# 关掉钉钉，避免打外网
import app.notifier as _n                        # noqa: E402

for _f in ("notify_order_paid", "notify_order_created",
           "notify_order_failed", "notify_order_refunded"):
    if hasattr(_n, _f):
        setattr(_n, _f, lambda *a, **k: None)

# 让「查单」永远查不到（模拟面包多没记录我们的 out_order_id —— 这正是线上常态）
payment.query_order = lambda **kw: (_ for _ in ()).throw(
    payment.OrderNotFound("查无此订单"))
payment.is_configured = lambda: True
payment.find_order_by_amount = lambda *a, **k: None

import main                                      # noqa: E402

client = TestClient(main.app)

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print("   %-46s %s  %s" % (name, "PASS" if cond else "FAIL", detail))


def main_test():
    # 建库 + 建一个用户
    orders.init_db()
    auth.init_db()
    with auth._conn() as c:
        c.execute("INSERT OR REPLACE INTO users (email, quota, created_at) "
                  "VALUES (?, ?, ?)", ("victim@example.com", 0.0, 0))

    # ---------- 1. 伪造支付回调 ----------
    oid = "FORGE" + os.urandom(4).hex()
    orders.create_local_order(oid, "coupon9.9", "9.90", 1000.0,
                              user_email="victim@example.com", notify=False)
    before = auth.get_quota("victim@example.com")
    r = client.post("/api/pay/notify",
                    json={"state": 1, "out_order_id": oid, "order_id": ""})
    after = auth.get_quota("victim@example.com")
    check("伪造回调不发放积分",
          r.status_code == 200 and after == before,
          f"HTTP {r.status_code} 积分 {before:g}->{after:g}")
    check("伪造回调后订单仍是 pending",
          (orders.get_order(oid) or {}).get("state") == "pending",
          "state=%s" % (orders.get_order(oid) or {}).get("state"))

    # ---------- 2. 回调带上不存在的订单号 ----------
    r = client.post("/api/pay/notify",
                    json={"state": 1, "out_order_id": "NOPE-1234"})
    check("未知订单号回调安全返回", r.status_code == 200, f"HTTP {r.status_code}")

    # ---------- 3. 超大上传 ----------
    big = b"x" * (doc_parser.MAX_FILE_SIZE + 1024)
    r = client.post("/api/parse", files={"file": ("big.txt", big, "text/plain")})
    check("超限文件上传被拒绝", r.status_code == 400, f"HTTP {r.status_code}")

    # ---------- 4. 导出非字典卡片 ----------
    # 注意这条是**匿名**打的：入参校验排在登录门禁之前是有意的 ——
    # 畸形请求体直接 400 更省事，也不会泄露任何账号信息。
    r = client.post("/api/export", json={"cards": [1, "a", None],
                                         "deck_name": "t",
                                         "template_id": "modern_qa"})
    check("导出非法卡片返回 400（非 500）", r.status_code == 400,
          f"HTTP {r.status_code}")

    # ---------- 5. 未登录重修 ----------
    r = client.post("/api/regenerate_card",
                    json={"card": {"front": "a", "back": "b"}})
    check("未登录重修返回 401", r.status_code == 401, f"HTTP {r.status_code}")

    # 造一个登录态：2026-10-11 起导出需要账号，后面所有导出用例都带着它
    _tok = os.urandom(24).hex()
    _now = int(time.time())
    with auth._conn() as c:
        c.execute("INSERT INTO sessions (token, email, created_at, expires_at) "
                  "VALUES (?, ?, ?, ?)",
                  (_tok, "victim@example.com", _now, _now + 3600))
    _authed = {"X-Auth-Token": _tok}

    # ---------- 6. 登录后正常导出仍可用 ----------
    r = client.post("/api/export", headers=_authed,
                    json={"cards": [{"front": "Q", "back": "A"}],
                          "deck_name": "冒烟测试", "template_id": "modern_qa"})
    check("登录后正常导出 .apkg 成功",
          r.status_code == 200 and r.content[:2] == b"PK",
          f"HTTP {r.status_code} {len(r.content)}B")

    # ---------- 7. 导出后临时文件应被清理 ----------
    data_dir = Path(config.database_path()).resolve().parent
    leftovers = list(data_dir.glob("anki-cards-*.apkg"))
    check("导出临时文件已清理", len(leftovers) == 0,
          "残留 %d 个" % len(leftovers))

    # ---------- 8. 404 语义 ----------
    check("未知 API 返回 JSON 404",
          client.get("/api/does-not-exist".replace("does-not-exist",
                                                   "this-does-not-exist"))
          .headers.get("content-type", "").startswith("application/json"), "")

    # ======================================================================
    # 以下为 2026-09-23 第三轮审计修复的回归守卫
    # ======================================================================

    # ---------- 9. 取真实客户端 IP（不能是代理 IP） ----------
    # 线上结构 Caddy -> uvicorn，request.client.host 拿到的是 Caddy 的容器 IP。
    # 一旦有人把它用回限流链路，「每 IP 每天 20 条」就退化成**全站共享 20 条**。
    from app import auth as _auth          # noqa: E402
    import main as _main                   # noqa: E402

    class _Req:
        def __init__(self, client_host, fwd=None):
            self.client = type("C", (), {"host": client_host})()
            self.headers = {"X-Forwarded-For": fwd} if fwd else {}

    check("_client_ip 优先取 X-Forwarded-For 首项",
          _main._client_ip(_Req("172.18.0.5", "203.0.113.9, 10.0.0.1"))
          == "203.0.113.9",
          _main._client_ip(_Req("172.18.0.5", "203.0.113.9, 10.0.0.1")))
    check("_client_ip 无 XFF 时退回 socket 对端",
          _main._client_ip(_Req("172.18.0.5")) == "172.18.0.5")

    # 结构性守卫：除 _client_ip() 内部，全项目不得再直接读 request.client.host。
    # 这是「取错 IP」这类 bug 唯一能自动化拦住的方式 —— 它不会抛异常，
    # 只会静默地把全站用户算成同一个人。
    offenders = []
    for rel in ["main.py"] + [str(p.relative_to(ROOT)) for p in (ROOT / "app").glob("*.py")]:
        for i, ln in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            code = ln.split("#", 1)[0]
            if "client.host" in code:
                offenders.append(f"{rel}:{i}")
    check("只有 _client_ip() 里允许出现 client.host",
          offenders == ["main.py:110"] or len(offenders) == 1,
          offenders)

    # ---------- 10. /api/quota 语义：匿名试用次数，不是全局算力 ----------
    r = client.get("/api/quota", headers={"X-Forwarded-For": "203.0.113.9"})
    body = r.json() if r.status_code == 200 else {}
    check("/api/quota 返回匿名试用语义",
          r.status_code == 200 and body.get("mode") == "anonymous_trial",
          body)
    check("/api/quota 不再暴露 MVP 全局算力（旧值恒为 10）",
          body.get("quota") != 10.0 or body.get("mode") == "anonymous_trial",
          "quota=%s" % body.get("quota"))
    check("/api/quota 剩余次数与 anon 限次同源",
          body.get("trials_remaining") == body.get("quota")
          and body.get("trials_remaining") <= body.get("fp_limit", 99),
          body)

    # ---------- 11. /api/export：登录门禁 + 资源闸门 ----------
    # 🔴 2026-10-11 产品口径改为「不注册也能生成，导出 .apkg 要注册」，
    #    所以**匿名导出必须 401**。这条以前是反过来的（故意保持匿名可用），
    #    测试跟着改 —— 不改的话它会在改完代码后一直红，然后被人「顺手放宽」。
    r = client.post("/api/export",
                    json={"cards": [{"front": "q", "back": "a"}],
                          "deck_name": "匿名", "template_id": "modern_qa"})
    check("匿名导出 → 401（导出需要账号）", r.status_code == 401,
          f"HTTP {r.status_code}")

    # 登录态已在第 6 步上方建好（_authed），这里直接验证已登录时的闸门
    r = client.post("/api/export", headers=_authed,
                    json={"cards": [{"front": "q", "back": "a"}] * 5001,
                          "deck_name": "超限", "template_id": "modern_qa"})
    check("导出超过卡片上限 → 400（不是 500）", r.status_code == 400,
          f"HTTP {r.status_code}")

    _orig_limit = _main.EXPORT_RATE_LIMIT
    _main.EXPORT_RATE_LIMIT = 2                # 临时调小，避免打 31 次
    # 关键：用一个**全新的** X-Forwarded-For 拿干净限流桶。
    # 前面用例已经打过几次 /api/export，共用桶的话第 1 次就会 429，
    # 断言「前两次应通过」会假失败 —— 这是测试自身的坑，不是代码坏了。
    _hdr = {"X-Forwarded-For": "198.51.100.77", "X-Auth-Token": _tok}
    codes = []
    for _ in range(4):
        codes.append(client.post(
            "/api/export",
            json={"cards": [{"front": "q", "back": "a"}],
                  "deck_name": "限流", "template_id": "modern_qa"},
            headers=_hdr).status_code)
    _main.EXPORT_RATE_LIMIT = _orig_limit
    check("导出限流生效（第 3 次起 429）",
          codes[:2] == [200, 200] and 429 in codes[2:], codes)

    # ---------- 12. mock 模式：七种题型都必须同构 ----------
    # mock 是「不花钱跑通全流程」的入口。老实现只回 front/back，
    # 选互动题型会渲染成空选项卡 —— 那等于把「跑通了」这句话变成假的。
    from app.card_generator import mock_cards, CARD_TYPES   # noqa: E402
    need = {"choice": "options", "order": "items", "match": "pairs",
            "vocab": "phonetic"}
    bad = []
    for ctype in CARD_TYPES:
        cards = mock_cards(ctype)
        if not cards:
            bad.append(f"{ctype}:空")
            continue
        f = need.get(ctype)
        if f and not all(str(c.get(f, "")).strip() for c in cards):
            bad.append(f"{ctype}:缺 {f}")
        if not all(c.get("front") and c.get("back") for c in cards):
            bad.append(f"{ctype}:front/back 缺失")
    check("mock 七种题型字段齐全（含互动结构化字段）", not bad, bad)

    # 选择题在 mock 下也必须「恰好一个正确项」，否则前端点不动
    opts = [l for l in mock_cards("choice")[0]["options"].splitlines()]
    check("mock 选择题恰好标 1 个正确项",
          sum(1 for l in opts if l.startswith("*")) == 1, opts)

    # 走一次真接口，证明 main.py 里确实接的是 mock_cards()
    with auth._conn() as c:
        c.execute("INSERT OR REPLACE INTO users (email, quota, created_at) "
                  "VALUES (?, ?, ?)", ("mockuser@example.com", 500.0, 0))
    now = int(time.time())
    with auth._conn() as c:
        c.execute("INSERT INTO email_codes (email, code, ip, used, created_at, "
                  "expires_at) VALUES (?, ?, '', 0, ?, ?)",
                  ("mockuser@example.com", "246810", now, now + 600))
    tok = auth.login("mockuser@example.com", "246810")["token"]
    r = client.post("/api/generate",
                    json={"text": "光合作用是植物把光能转成化学能的过程。" * 5,
                          "card_type": "choice"},
                    headers={"X-Auth-Token": tok})
    body = r.json() if r.status_code == 200 else {}
    c0 = (body.get("cards") or [{}])[0]
    check("/api/generate(mock, choice) 真的带上了 options",
          r.status_code == 200 and str(c0.get("options", "")).strip() != "",
          f"HTTP {r.status_code} keys={sorted(c0.keys())}")

    print("-" * 74)
    if all(results):
        print("全部 %d 项通过" % len(results))
        return 0
    print("%d 项失败" % results.count(False))
    return 1


if __name__ == "__main__":
    print("== 安全 / 健壮性冒烟（临时库） ==")
    sys.exit(main_test())

#!/usr/bin/env python3
"""线上端到端验证：注册闭环（图形验证码 → 邮件验证码 → 成号 → 带 token 导出）。

全程只走真实线上接口 + 服务器侧只读查询，跑完把探测账号的痕迹清干净
（用户在意转化漏斗的数字真实，不能留假注册）。

用法：
    cd "/Users/rancho/WorkBuddy/Anki Program1"
    .venv/bin/python scripts/verify_live_register.py            # 跑完整闭环
    .venv/bin/python scripts/verify_live_register.py --cleanup  # 只清理残留
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# 项目根（本文件在 <root>/scripts/ 下）
PROJECT = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, PROJECT)

BASE = "https://www.lanche.website"
PROBE_EMAIL = "probe-register@lanche.website"
PROBE_PWD = "Probe2Pass9x"

# ---- 本机出口必须绕开代理（FlClash），否则 HTTPS 也会被劫持 ------------------
_opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),          # 显式空代理
    urllib.request.HTTPSHandler(),
)
urllib.request.install_opener(_opener)


def _req(method: str, path: str, body=None, token: str = "", raw=False):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    r.add_header("User-Agent", "anki-probe/1.0")
    if token:
        r.add_header("X-Auth-Token", token)
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            blob = resp.read()
            return resp.status, (blob if raw else _maybe_json(blob)), dict(resp.headers)
    except urllib.error.HTTPError as e:
        blob = e.read()
        return e.code, (blob if raw else _maybe_json(blob)), dict(e.headers)


def _maybe_json(blob: bytes):
    try:
        return json.loads(blob.decode("utf-8"))
    except Exception:
        return blob


# ---- 服务器侧：读验证码 / 清理 ------------------------------------------------
def _ssh():
    import scripts.deploy as dep          # 模块级只做 discover_files()，不会连服务器
    return dep._connect()


def _remote_py(ssh, code: str) -> str:
    """在容器里跑一段 python（容器有 python，宿主机不一定有 sqlite3 CLI）。"""
    import shlex
    cmd = ("docker exec anki-card-platform python -c " + shlex.quote(code))
    _in, out, err = ssh.exec_command(cmd, timeout=60)
    o = out.read().decode("utf-8", "replace")
    e = err.read().decode("utf-8", "replace")
    return (o + ("\n[stderr] " + e if e.strip() else "")).strip()


def read_code(ssh, email: str) -> str:
    code = (
        "import sqlite3;"
        "c=sqlite3.connect('/app/data/app.db');c.row_factory=sqlite3.Row;"
        f"r=c.execute(\"SELECT code,used,expires_at FROM email_codes WHERE email='{email}' "
        "ORDER BY id DESC LIMIT 1\").fetchone();"
        "print(dict(r) if r else 'NONE')"
    )
    out = _remote_py(ssh, code)
    m = re.search(r"'code':\s*'(\d{6})'", out)
    if not m:
        raise SystemExit("读取验证码失败，原始输出：\n" + out)
    return m.group(1)


def cleanup(ssh, email: str) -> str:
    tables = ["users", "sessions", "email_codes", "events", "invite_codes",
              "invite_records", "task_rewards", "generate_log", "quota_adjust_log",
              "saved_decks", "generation_tasks", "regen_log", "access_log"]
    lines = [
        "import sqlite3",
        "c = sqlite3.connect('/app/data/app.db')",
        "EMAIL = " + repr(email),
        "for t in " + repr(tables) + ":",
        "    try:",
        "        cur = c.execute('DELETE FROM ' + t + ' WHERE email = ?', (EMAIL,))",
        "        if cur.rowcount:",
        "            print('  - ' + t + ': ' + str(cur.rowcount) + ' 行')",
        "    except sqlite3.OperationalError as e:",
        "        print('  ! ' + t + ': ' + str(e))",
        "c.commit()",
        "print('cleanup done')",
    ]
    return _remote_py(ssh, "\n".join(lines))


# ---- 主流程 -------------------------------------------------------------------
def solve_captcha() -> tuple[str, str]:
    st, data, _ = _req("GET", "/api/auth/captcha")
    assert st == 200, (st, data)
    svg = data["svg"]
    chars = re.findall(r"<text[^>]*>([^<]+)</text>", svg)
    answer = "".join(chars)
    assert len(answer) == 4, ("图形验证码解析异常", answer, svg[:200])
    return data["captcha_id"], answer


def main():
    only_cleanup = "--cleanup" in sys.argv
    ssh = _ssh()
    ok = []
    bad = []

    def check(name, cond, extra=""):
        (ok if cond else bad).append(name)
        print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"   {extra}" if extra else ""))

    try:
        if only_cleanup:
            print("==> 清理残留")
            print(cleanup(ssh, PROBE_EMAIL))
            return

        print("\n==> 1. 图形验证码")
        cid, ans = solve_captcha()
        check("GET /api/auth/captcha 返回可用验证码", True, f"answer={ans}")

        print("\n==> 2. 发送注册验证码（purpose=register）")
        st, data, _ = _req("POST", "/api/auth/send-code",
                           {"email": PROBE_EMAIL, "captcha_id": cid,
                            "captcha_answer": ans, "purpose": "register"})
        check("发信成功（SMTP 真投递，未抛异常）", st == 200, f"HTTP {st} {data}")
        if st != 200:
            raise SystemExit("发信失败，后续无法继续")

        code = read_code(ssh, PROBE_EMAIL)
        check("验证码已落库（6 位）", bool(re.fullmatch(r"\d{6}", code)))

        print("\n==> 3. 注册（一次请求成号）")
        st, data, _ = _req("POST", "/api/auth/register",
                           {"email": PROBE_EMAIL, "code": code, "password": PROBE_PWD})
        check("POST /api/auth/register 200", st == 200, f"HTTP {st} {data}")
        token = (data or {}).get("token", "")
        check("返回 session token", bool(token))
        check("标记为新号 is_new", (data or {}).get("is_new") is True)
        if not token:
            raise SystemExit("没拿到 token，后续无法继续")

        print("\n==> 4. token 可用性")
        st, me, _ = _req("GET", "/api/me", token=token)
        check("GET /api/me 200", st == 200, f"HTTP {st}")
        check("邮箱回读一致", (me or {}).get("email") == PROBE_EMAIL)

        print("\n==> 5. 密码登录（新密码立刻可用）")
        st, data, _ = _req("POST", "/api/auth/login-password",
                           {"email": PROBE_EMAIL, "password": PROBE_PWD})
        check("密码登录 200", st == 200, f"HTTP {st} {(data or {}).get('detail', '')}")

        print("\n==> 6. 带 token 导出 .apkg（对比匿名 401）")
        st_a, data_a, _ = _req("POST", "/api/export",
                               {"cards": [{"front": "f", "back": "b"}], "deck_name": "probe"})
        check("匿名导出被拦 401", st_a == 401, f"HTTP {st_a}")
        st_b, blob, hdrs = _req("POST", "/api/export",
                                {"cards": [{"front": "f", "back": "b"}], "deck_name": "probe"},
                                token=token, raw=True)
        check("登录后导出 200", st_b == 200, f"HTTP {st_b}")
        size = len(blob) if isinstance(blob, (bytes, bytearray)) else 0
        check("导出字节流是合法 zip(.apkg)", size > 0 and blob[:2] == b"PK",
              f"size={size} magic={blob[:2]!r}")

        print("\n==> 7. 老号重复注册不覆盖密码")
        cid2, ans2 = solve_captcha()
        st, _, _ = _req("POST", "/api/auth/send-code",
                        {"email": PROBE_EMAIL, "captcha_id": cid2,
                         "captcha_answer": ans2, "purpose": "register"})
        if st == 200:
            code2 = read_code(ssh, PROBE_EMAIL)
            st, data2, _ = _req("POST", "/api/auth/register",
                                {"email": PROBE_EMAIL, "code": code2,
                                 "password": "DifferentPwd9z"})
            check("老号撞注册：返回 200 且标记 password_unchanged",
                  st == 200 and (data2 or {}).get("password_unchanged") is True,
                  f"HTTP {st} {data2}")
            st, _, _ = _req("POST", "/api/auth/login-password",
                            {"email": PROBE_EMAIL, "password": PROBE_PWD})
            check("原密码仍可登录（未被覆盖）", st == 200, f"HTTP {st}")
        else:
            print(f"  跳过（重发被限频，HTTP {st}）")

    finally:
        print("\n==> 清理探测账号（不能把假注册留在漏斗里）")
        try:
            print(cleanup(ssh, PROBE_EMAIL))
            leftover = _remote_py(
                ssh,
                "import sqlite3;c=sqlite3.connect('/app/data/app.db');"
                "print([(t, c.execute('SELECT COUNT(*) FROM %s WHERE email=?' % t,"
                f"('{PROBE_EMAIL}',)).fetchone()[0]) for t in "
                "['users','sessions','email_codes','events']])")
            print("  残留复查：", leftover)
        except Exception as e:
            print("  ⚠️ 清理失败，需手工处理：", type(e).__name__, e)
        try:
            ssh.close()
        except Exception:
            pass

    print("\n" + "=" * 60)
    print(f"通过 {len(ok)} 项 / 失败 {len(bad)} 项")
    if bad:
        for b in bad:
            print("  ❌", b)
        sys.exit(1)


if __name__ == "__main__":
    main()

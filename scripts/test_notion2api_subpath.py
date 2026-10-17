#!/usr/bin/env python3
"""Notion2API 子路径部署 · 线上验收（在**服务器侧**跑，绕开本机 FlClash 的假阴性）。

为什么在服务器上跑：
    本机开着 FlClash，curl 打线上会假性 9~15 秒，甚至被判超时；
    裸域还会被 Caddy 301 到 www，整片断言会假失败。
    因此这里把探针脚本送到服务器执行，并用 --resolve 把域名钉到 127.0.0.1，
    走的是「Caddy 真实 TLS + 真实路由」这条真链路，与用户浏览器同路径。

用法：
    .venv/bin/python scripts/test_notion2api_subpath.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
HOST_HDR = "www.lanche.website"

REMOTE_SCRIPT = r"""
SUB=/notion2api
CFG=/opt/notion2api/config/config.json
ENVF=/opt/ankicraft/.env
KEY=$(sed -n 's/.*"api_key"[ ]*:[ ]*"\([^"]*\)".*/\1/p' "$CFG" | head -1)
AU=$(sed -n 's/^ADMIN_USER=//p' "$ENVF" | head -1); AU=${AU:-admin}
AP=$(sed -n 's/^ADMIN_PASS=//p' "$ENVF" | head -1)
R="--resolve __HOST__:443:127.0.0.1"
U="https://__HOST__"

code() { curl -s $R -o /dev/null -w '%{http_code}' "$@"; }
loc()  { curl -s $R -o /dev/null -D - "$@" 2>/dev/null | tr -d '\r' | awk 'tolower($1)=="location:"{print $2}'; }
line() { printf '  %-46s %s\n' "$1" "$2"; }
fail=0
want() { # want <期望> <实际> <描述>
  if [ "$1" = "$2" ]; then printf '  ✅ %-44s %s\n' "$3" "$2";
  else printf '  ❌ %-44s 期望 %s，实际 %s\n' "$3" "$1" "$2"; fail=$((fail+1)); fi
}

echo "== A. 容器与端口隔离 =="
line "容器状态" "$(docker ps --filter name=notion2api --format '{{.Status}}')"
line "端口映射（必须只有 127.0.0.1）" "$(docker port notion2api 8787 2>/dev/null | tr '\n' ' ')"
line "重启策略" "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' notion2api 2>/dev/null)"
line "宿主监听地址" "$(ss -lntp 2>/dev/null | awk '$4 ~ /:8787$/{print $4}' | tr '\n' ' ')"
[ -n "$AP" ] || { echo "  ❌ 读不到 ADMIN_PASS，后续登录检查会跳过"; }
[ -n "$KEY" ] || { echo "  ❌ 读不到 api_key"; }

echo
echo "== B. 裸前缀 308 =="
want 308 "$(code "$U$SUB")" "GET /notion2api"
line "→ 跳转目标" "$(loc "$U$SUB")"

echo
echo "== C. 未登录时的分流 =="
want 401 "$(code -H 'Accept: application/json' "$U$SUB/admin")" "XHR 拿 401"
want 302 "$(code -H 'Accept: text/html' "$U$SUB/admin")" "浏览器导航拿 302"
line "→ 302 去处" "$(loc -H 'Accept: text/html' "$U$SUB/admin")"
EVIL=$(loc -H 'Accept: text/html' "$U/api/admin/gate?next=//evil.com")
case "$EVIL" in
  *evil.com*) printf '  ❌ %-44s %s\n' "开放重定向防护" "$EVIL"; fail=$((fail+1));;
  *)          printf '  ✅ %-44s %s\n' "开放重定向防护（next=//evil.com 被拒）" "$EVIL";;
esac

echo
echo "== D. 开放接口（不过 passkey）=="
want 200 "$(code "$U$SUB/healthz")" "/notion2api/healthz"
want 401 "$(code "$U$SUB/v1/models")" "/v1/models 无 key"
want 200 "$(code -H "Authorization: Bearer $KEY" "$U$SUB/v1/models")" "/v1/models 带 key"
N=$(curl -s $R -H "Authorization: Bearer $KEY" "$U$SUB/v1/models" | grep -o '"id":"' | wc -l | tr -d ' ')
line "→ 模型数量" "$N"

echo
echo "== E. passkey 门禁后的真链路（用真实管理员会话）=="
J=/tmp/n2a_jar.$$
want 200 "$(curl -s $R -o /dev/null -w '%{http_code}' -c "$J" -X POST \
   -H 'Content-Type: application/json' \
   -d "{\"username\":\"$AU\",\"password\":\"$AP\"}" "$U/api/admin/login")" "管理后台登录"
want 1 "$(grep -c lanadm "$J" 2>/dev/null | head -1)" "登录后 Cookie 含 lanadm"
want 200 "$(code -b "$J" "$U$SUB/admin")" "带 Cookie 进 /notion2api/admin"
want 200 "$(code -b "$J" "$U$SUB/admin/accounts")" "带 Cookie 读 /admin/accounts（免二次密码）"
# 🔴 关键回归：门禁放行后 /admin/verify 必须回报 authenticated:true，
#    否则前端仍会弹密码框（2026-10-12 踩过的坑：adminAuthOK 认 gate，
#    但 handleAdminVerify 只认面板自己的 session token）。
want 200 "$(code -b "$J" "$U$SUB/admin/verify")" "门禁后 /admin/verify 200"
want 1 "$(curl -s $R -b "$J" "$U$SUB/admin/verify" | grep -c '"authenticated":true')" "门禁后 /admin/verify 报 authenticated:true（免二次密码真生效）"
NOHDR=$(code "$U$SUB/admin")                       # 同一个地址、不带 Cookie
want 401 "$NOHDR" "不带 Cookie 的同地址被拦（门禁真的在生效）"
BAD=0; TOTAL=0
# 注意排除 `\`：Next 把资源 URL 也写进了 JS 字符串里（形如 href=\"/x.css\"），
# 用 [^"]* 会把结尾的反斜杠一起吃进来，拼出一个必然 404 的假 URL。
for f in $(curl -s $R -b "$J" "$U$SUB/admin" | grep -oE '/notion2api/admin/_next/static/[^"\\ ]*' | sort -u); do
  TOTAL=$((TOTAL+1)); c=$(code -b "$J" "$U$f"); [ "$c" = "200" ] || { printf '  ❌ %s → %s\n' "$f" "$c"; BAD=$((BAD+1)); }
done
want 0 "$BAD" "全部 $TOTAL 个静态资源均 200"
curl -s $R -b "$J" -o /dev/null -X POST "$U/api/admin/logout" >/dev/null 2>&1
rm -f "$J"

echo
echo "== F. 邻近路径不被误吞（应 404 或走主站）=="
for p in /notion2apiX /notion2api-y /notion2api/v2 /notion2ap; do
  C=$(code "$U$p"); case "$C" in 404|200) printf '  ✅ %-44s %s\n' "$p" "$C";; *) printf '  ❌ %-44s %s\n' "$p" "$C"; fail=$((fail+1));; esac
done

echo
echo "== G. 主站无回归 =="
GRE=0
for p in / /app /intro /status /blog /learn /compare /faq /llms.txt /abroad /gmail /api-manage; do
  C=$(code "$U$p"); [ "$C" = "200" ] || { printf '  ❌ %-44s %s\n' "$p" "$C"; GRE=$((GRE+1)); }
done
for p in /api-codearts /api-antigravity; do
  C=$(code "$U$p"); [ "$C" = "308" ] || { printf '  ❌ %-44s %s\n' "$p" "$C"; GRE=$((GRE+1)); }
done
for p in /api-codearts/ /api-antigravity/; do
  C=$(code "$U$p"); [ "$C" = "200" ] || { printf '  ❌ %-44s %s\n' "$p" "$C"; GRE=$((GRE+1)); }
done
want 0 "$GRE" "既有 16 条路由全部正常"

echo
if [ "$fail" = "0" ]; then echo "✅ 全部验收通过"; else echo "❌ 失败 $fail 项"; fi
"""


def main() -> int:
    spec = importlib.util.spec_from_file_location("dep", PROJ / "scripts" / "deploy.py")
    dep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dep)

    print(f"==> 连接 {dep.HOST} 执行线上验收 ...")
    ssh = dep._connect()

    sftp = ssh.open_sftp()
    with sftp.open("/tmp/n2a_accept.sh", "w") as f:
        f.write(REMOTE_SCRIPT.replace("__HOST__", HOST_HDR))
    sftp.close()

    _, out, err = ssh.exec_command("bash /tmp/n2a_accept.sh; echo \"EXIT=$?\"", timeout=300)
    print(out.read().decode(errors="replace"))
    e = err.read().decode(errors="replace")
    if e.strip():
        print("[stderr] " + e)
    ssh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

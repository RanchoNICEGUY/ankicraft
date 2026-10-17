#!/usr/bin/env python3
"""把 **gxNotion2API**（gxmst/gxNotion2API，GALIAIS/Notion2API 的活跃分支）部署到
香港服务器，仍挂在 lanche.website/notion2api 子路径下（URL 与 API key 均不变）。

为什么换成这个分支（2026-10-13）：
    原版（GALIAIS，2026-05）把请求钉在账号的**默认工作区**上，而我们的默认工作区
    是个人区（personal/free）→ Notion 对个人区的程序化 AI 请求回 `temporarily-unavailable`。
    gx 分支做了原版没有的加固：
      · 工作区资格判定（只认 Business/Enterprise）+ 按 tier 优选工作区 → 自动选中 Fini Habit(business)
      · surf/utls Chrome 指纹传输
      · 429 遵守 Retry-After、trust-rule-denied 暂停、quota-exhausted 退避
      · 轮询最终答案兜底、会话线程复用
    实测：刷新工作区元数据后，auto 模型 3/3 返回 `OK`。

服务器零编译（同 deploy_notion2api.py 的理由：2 核 2G 上编译会 OOM）：
    本机交叉编译 linux/amd64 静态二进制 + 本机构建前端（子路径前缀烘焙），
    服务器只做 COPY 进 alpine。

前置（本机）：
    · 前端已按子路径构建：
        cd frontend
        unset NODE_OPTIONS BASH_ENV CODEBUDDY_BROKERED_FS_HOOK_ENABLED
        NEXT_PUBLIC_BASE_PATH=/notion2api NEXT_PUBLIC_BACKEND_BASE_URL=/notion2api \
            npm run build:static
    · Go 交叉编译（本脚本自动做）

用法：
    .venv/bin/python scripts/deploy_notion2api_gx.py                # 编译 + 上传 + 组装 + 起容器
    .venv/bin/python scripts/deploy_notion2api_gx.py --no-compile   # 复用 dist/ 二进制
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
SRC = Path("/Users/rancho/WorkBuddy/notion2api-gx")
REMOTE = "/opt/notion2api"
DIST = SRC / "dist"

GO_ROOT = Path("/Users/rancho/.workbuddy/binaries/go/go1.25.14")
GO_BIN = GO_ROOT / "bin" / "go"
GO_CACHE = Path("/Users/rancho/.workbuddy/binaries/go/cache")
GO_MODCACHE = Path("/Users/rancho/.workbuddy/binaries/go/mod")

BINARY_NAME = "notion2api"
LITE_DOCKERFILE = "Dockerfile.lite"

LITE_DOCKER = """\
# ⚠️ 自动生成，勿手改 —— 由 scripts/deploy_notion2api_gx.py 写出。
FROM alpine:3.22
ENV TZ=Asia/Shanghai
WORKDIR /app

RUN apk add --no-cache ca-certificates tzdata curl tini \\
    && mkdir -p /app/config /app/data/notion_accounts /app/static

COPY notion2api /app/notion2api
COPY static /app/static
COPY config.docker.json /app/config/config.default.json
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN sed -i 's/\\r$//' /usr/local/bin/docker-entrypoint.sh \\
    && chmod +x /usr/local/bin/docker-entrypoint.sh /app/notion2api

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \\
    CMD curl -fsS http://127.0.0.1:8787/healthz || exit 1

ENTRYPOINT ["/sbin/tini", "--", "docker-entrypoint.sh"]
CMD ["./notion2api", "--config", "/app/config/config.json"]
"""

COMPOSE = """\
# gxNotion2API（Notion AI → OpenAI 兼容接口 + 管理台）
# 生成者：scripts/deploy_notion2api_gx.py —— 手改会被下次部署覆盖。
services:
  notion2api:
    build:
      context: ./app
      dockerfile: Dockerfile.lite
    image: notion2api:lite
    container_name: notion2api
    restart: unless-stopped
    # 🔴 只绑回环：云主机没有防火墙，绑 0.0.0.0 = 服务直接公网可达，绕过 Caddy 门禁。
    ports:
      - "127.0.0.1:8787:8787"
    volumes:
      - ./config/config.json:/app/config/config.json:rw
      - ./data:/app/data
    environment:
      TZ: Asia/Shanghai
      # 门禁共享密钥：Caddy 门禁通过后覆写 X-N2A-Gate，面板据此免二次密码。
      N2A_GATE_SECRET: ${N2A_GATE_SECRET}
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8787/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s
    stop_grace_period: 20s
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    command: ["./notion2api", "--config", "/app/config/config.json"]
"""


def _load_deploy():
    spec = importlib.util.spec_from_file_location("dep", PROJ / "scripts" / "deploy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(ssh, cmd: str, timeout: int = 900):
    _, out, err = ssh.exec_command(cmd, timeout=timeout)
    return out.read().decode(errors="replace"), err.read().decode(errors="replace")


def compile_binary() -> Path:
    if not GO_BIN.is_file():
        raise SystemExit(f"❌ 找不到本机 Go 工具链：{GO_BIN}")
    DIST.mkdir(parents=True, exist_ok=True)
    out = DIST / BINARY_NAME
    env = dict(os.environ)
    env.update({
        "GOOS": "linux", "GOARCH": "amd64", "CGO_ENABLED": "0",
        "GOCACHE": str(GO_CACHE), "GOMODCACHE": str(GO_MODCACHE),
        "GOFLAGS": "-trimpath",
        "PATH": f"{GO_BIN.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
    })
    for junk in ("NODE_OPTIONS", "BASH_ENV", "CODEBUDDY_BROKERED_FS_HOOK_ENABLED"):
        env.pop(junk, None)
    print("==> 本机交叉编译 linux/amd64 ...")
    r = subprocess.run(
        [str(GO_BIN), "build", "-trimpath", "-ldflags", "-s -w",
         "-o", str(out), "./cmd/notion2api"],
        cwd=str(SRC), env=env, capture_output=True, text=True,
    )
    if r.returncode != 0:
        print(r.stdout[-3000:]); print(r.stderr[-3000:])
        raise SystemExit("❌ 编译失败")
    chk = subprocess.run(["file", str(out)], capture_output=True, text=True).stdout
    print("   " + chk.strip())
    if "ELF 64-bit" not in chk or "x86-64" not in chk or "statically linked" not in chk:
        raise SystemExit(f"❌ 产物不合格：{chk}")
    print(f"   大小 {out.stat().st_size / 1048576:.1f} MB")
    return out


def build_context_tar(binary: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(str(binary), arcname=BINARY_NAME)
        for item in ("static", "config.docker.json", "docker-entrypoint.sh"):
            p = SRC / item
            if not p.exists():
                raise SystemExit(f"❌ 构建上下文缺 {p}")
            tf.add(str(p), arcname=item)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-compile", action="store_true")
    a = ap.parse_args()

    idx = SRC / "static" / "admin" / "index.html"
    if not idx.is_file():
        raise SystemExit("❌ 找不到 static/admin/index.html（先在 frontend 跑 npm run build:static）")
    if "/notion2api/admin" not in idx.read_text(encoding="utf-8"):
        raise SystemExit("❌ static/admin 里没有 /notion2api 前缀，前端没按子路径构建。")

    binary = DIST / BINARY_NAME
    if not a.no_compile:
        binary = compile_binary()
    elif not binary.is_file():
        raise SystemExit("❌ --no-compile 但 dist/notion2api 不存在")

    dep = _load_deploy()
    print(f"==> 连接 {dep.HOST} ...")
    ssh = dep._connect()

    # ---- 备份现有部署（含 data）----
    ts = time.strftime("%Y%m%d-%H%M%S")
    o, _ = _run(ssh, f"test -d {REMOTE} && cp -a {REMOTE} {REMOTE}.bak-{ts} && echo backed-up || echo no-old")
    print(f"==> 备份：{o.strip()} → {REMOTE}.bak-{ts}")

    _run(ssh, f"mkdir -p {REMOTE}/app {REMOTE}/config {REMOTE}/data/notion_accounts")

    # ---- 复用既有密钥 ----
    existing_env = _run(ssh, f"cat {REMOTE}/.env 2>/dev/null || true")[0]
    gate_secret = ""
    for line in existing_env.splitlines():
        if line.startswith("N2A_GATE_SECRET="):
            gate_secret = line.split("=", 1)[1].strip()
    existing_cfg = _run(ssh, f"cat {REMOTE}/config/config.json 2>/dev/null || true")[0]
    api_key = admin_password = ""
    if existing_cfg:
        try:
            _ec = json.loads(existing_cfg)
            api_key = (_ec.get("api_key") or "").strip()
            admin_password = (_ec.get("admin", {}).get("password") or "").strip()
        except Exception:
            pass
    if not gate_secret:
        gate_secret = secrets.token_urlsafe(36)
    if not api_key or api_key.startswith("change-me"):
        api_key = "sk-n2a-" + secrets.token_urlsafe(30)
    if not admin_password or admin_password.startswith("change-me"):
        admin_password = secrets.token_urlsafe(24)

    # ---- 上传构建上下文 ----
    payload = build_context_tar(binary)
    print(f"==> 上传构建上下文（{len(payload) / 1048576:.1f} MB）...")
    sftp = ssh.open_sftp()
    with sftp.open(f"{REMOTE}/context.tar.gz", "wb") as f:
        f.write(payload)
    sftp.close()
    o, e = _run(ssh, f"rm -rf {REMOTE}/app/* && cd {REMOTE}/app && "
                     f"tar xzf {REMOTE}/context.tar.gz && rm -f {REMOTE}/context.tar.gz && ls")
    if e.strip():
        print("[stderr] " + e)
    print("   解开后：" + " ".join(sorted(o.split())))

    # ---- 配置（以 gx 的模板为底，保留既有密钥）----
    cfg = json.loads((SRC / "config.docker.json").read_text(encoding="utf-8"))
    cfg["api_key"] = api_key
    cfg["admin"]["password"] = admin_password
    cfg["admin"]["token_ttl_hours"] = 24 * 30
    cfg["host"] = "0.0.0.0"
    cfg["port"] = 8787
    cfg["probe_json"] = "/app/data/models_probe.json"
    cfg["debug_upstream"] = False
    cfg.setdefault("models", [])
    cfg.setdefault("model_aliases", {})
    cfg["accounts"] = []
    # 🔴 出站必须走「住宅 IP」+ 「Chrome TLS 指纹」，缺一不可（2026-10-13 实测定位）：
    #   · 同一条请求体、同一账号、同一时刻：
    #       香港机房 IP  → 200 + 结构化错误 `subType=temporarily-unavailable, isRetryable=false`
    #       本机住宅 IP  → 正常 NDJSON，agent-inference 返回内容
    #     → Notion 拒绝**机房 IP**的 AI 推理。
    #   · 但只换 IP 还不够：本机 curl（住宅 IP）同样失败，本机 Python 反而成功
    #     → **客户端 TLS/HTTP 指纹**也被校验。
    #   · 正解 = surf（utls Chrome 指纹）**开** + 住宅出口代理 → 唯一提示词 10/10 全绿。
    #     （surf 单独开 = 机房 IP 失败；代理单独用 = Go 原生指纹失败。）
    cfg.setdefault("features", {})
    cfg["features"]["use_surf_main_transport"] = True
    cfg["features"]["allow_native_transport_fallback"] = True
    # 住宅出口：服务器 127.0.0.1:1080（Mac 反向隧道）→ 中继 172.23.0.1:1081（见 /etc/systemd/system/n2a-relay.service）
    cfg["proxy_mode"] = "socks5"
    cfg["proxy_url"] = "socks5://172.23.0.1:1081"

    sftp = ssh.open_sftp()
    for path, body in (
        (f"{REMOTE}/app/{LITE_DOCKERFILE}", LITE_DOCKER),
        (f"{REMOTE}/config/config.json", json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"),
        (f"{REMOTE}/.env", f"N2A_GATE_SECRET={gate_secret}\n"),
        (f"{REMOTE}/docker-compose.yml", COMPOSE),
    ):
        with sftp.open(path, "w") as f:
            f.write(body)
    sftp.close()
    _run(ssh, f"chmod 600 {REMOTE}/config/config.json {REMOTE}/.env")
    print("==> 配置已写入")

    # ---- 重建容器（服务器零编译）----
    print("==> docker compose up -d --build ...")
    o, e = _run(ssh, f"cd {REMOTE} && docker compose up -d --build 2>&1 | tail -20", timeout=900)
    print("\n".join("    " + ln for ln in (o + e).strip().splitlines()[-20:]))

    print("==> 等待 /healthz ...")
    ok = False
    for _ in range(40):
        o, _ = _run(ssh, "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/healthz")
        if o.strip() == "200":
            ok = True; break
        time.sleep(2)
    print("    healthz = %s" % ("200 ✅" if ok else "未就绪 ❌"))

    o, _ = _run(ssh, "docker ps --filter name=notion2api --format '{{.Names}} | {{.Status}} | {{.Ports}}'")
    print("    容器：\n" + "\n".join("      " + l for l in o.strip().splitlines()))
    if not ok:
        o, _ = _run(ssh, "docker logs notion2api 2>&1 | tail -30")
        print("---- 日志 ----\n" + o)

    ssh.close()
    print("\n==> 完成")
    print(f"    healthz={ok}    api_key={api_key}")
    print(f"    备份：{REMOTE}.bak-{ts}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

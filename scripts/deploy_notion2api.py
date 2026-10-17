#!/usr/bin/env python3
"""把 Notion2API 部署到香港服务器，挂在 lanche.website/notion2api 子路径下。

🔴 为什么服务器上**一次编译都不做**（2026-10-12 实测教训）：
    最初沿用上游 Dockerfile 在服务器上 `docker compose up -d --build`（Go 全量编译）。
    线上是 2 核 2G，同机还跑着 7 个生产容器。编译期间：
        · free 掉到 available 56MB，Swap 用到 1708 / 2047MB；
        · /proc/pressure/memory full avg10 冲到 60（严重抖动）；
        · 构建跑了 12 分钟还没结束。
    再差一步就是 OOM —— 内核挑中的受害者可能是 anki-card-platform。
    → 结论：**重活留给本机**。本脚本在本机交叉编译出 static 的 linux/amd64
      二进制，服务器只做「COPY 进 alpine」这种近乎零成本的镜像组装。

前置：
    本机 frontend/ 已构建过（static/admin 里的资源引用带 /notion2api 前缀）：
        cd frontend
        unset NODE_OPTIONS BASH_ENV CODEBUDDY_BROKERED_FS_HOOK_ENABLED
        NEXT_PUBLIC_BASE_PATH=/notion2api NEXT_PUBLIC_BACKEND_BASE_URL=/notion2api \
            npm run build:static

用法：
    .venv/bin/python scripts/deploy_notion2api.py             # 编译 + 上传 + 组装 + 起容器
    .venv/bin/python scripts/deploy_notion2api.py --no-compile # 复用已有二进制，只同步配置并重启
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
SRC = Path("/Users/rancho/WorkBuddy/notion2api")
REMOTE = "/opt/notion2api"
DIST = SRC / "dist"

GO_ROOT = Path("/Users/rancho/.workbuddy/binaries/go/go1.25.14")
GO_BIN = GO_ROOT / "bin" / "go"
GO_CACHE = Path("/Users/rancho/.workbuddy/binaries/go/cache")
GO_MODCACHE = Path("/Users/rancho/.workbuddy/binaries/go/mod")

BINARY_NAME = "notion2api"
LITE_DOCKERFILE = "Dockerfile.lite"

# 极简镜像：只装运行时依赖，不含任何编译工具链。
# 与上游 Dockerfile 的最终阶段一致（alpine + tzdata + curl + tini）。
LITE_DOCKER = """\
# ⚠️ 自动生成，勿手改 —— 由 scripts/deploy_notion2api.py 写出。
# 与上游 Dockerfile 最终阶段的唯一差异：二进制是**本机交叉编译好**直接 COPY 进来的，
# 镜像里没有 golang 阶段，服务器不做任何编译（见脚本头部为何如此）。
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
# Notion2API（Notion AI → OpenAI 兼容接口 + 管理台）
# 生成者：scripts/deploy_notion2api.py —— 手改会被下次部署覆盖。
services:
  notion2api:
    build:
      context: ./app
      dockerfile: Dockerfile.lite
    image: notion2api:lite
    container_name: notion2api
    restart: unless-stopped
    # 🔴 只绑回环：云主机没有防火墙，绑 0.0.0.0 = 服务直接公网可达，
    #    绕过 Caddy 的 passkey 门禁。容器内仍监听 0.0.0.0（否则端口映射不到）。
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
    """本机交叉编译 linux/amd64 静态二进制。"""
    if not GO_BIN.is_file():
        raise SystemExit(
            f"❌ 找不到本机 Go 工具链：{GO_BIN}\n"
            "   安装（隔离目录，不污染系统）：\n"
            "     mkdir -p ~/.workbuddy/binaries/go && "
            "curl -fL -o /tmp/go.tgz https://go.dev/dl/go1.25.14.darwin-arm64.tar.gz && "
            "mkdir -p ~/.workbuddy/binaries/go/go1.25.14 && "
            "tar -xzf /tmp/go.tgz -C ~/.workbuddy/binaries/go/go1.25.14 --strip-components=1")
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
        print(r.stdout[-3000:])
        print(r.stderr[-3000:])
        raise SystemExit("❌ 编译失败")
    # 交叉编译产物必须是静态链接的 Linux ELF，否则 alpine 里起不来
    chk = subprocess.run(["file", str(out)], capture_output=True, text=True).stdout
    print("   " + chk.strip())
    if "ELF 64-bit" not in chk or "x86-64" not in chk:
        raise SystemExit(f"❌ 产物不是 x86-64 ELF：{chk}")
    if "statically linked" not in chk:
        raise SystemExit(f"❌ 产物不是静态链接（alpine 跑不了）：{chk}")
    print(f"   大小 {out.stat().st_size / 1048576:.1f} MB")
    return out


def build_context_tar(binary: Path) -> bytes:
    """最小构建上下文：预编译二进制 + 静态资源 + 配置模板。"""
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
    ap.add_argument("--no-compile", action="store_true",
                    help="复用 dist/ 里已有的二进制，不重新编译")
    a = ap.parse_args()

    if not (SRC / "static" / "admin" / "index.html").is_file():
        raise SystemExit(
            "❌ 找不到已构建的 static/admin/index.html。\n"
            "   先在 frontend/ 跑 npm run build:static（见本脚本头部）。")
    if '"/notion2api"' not in (SRC / "static" / "admin" / "index.html").read_text(
            encoding="utf-8") and "/notion2api" not in (
            SRC / "static" / "admin" / "index.html").read_text(encoding="utf-8"):
        raise SystemExit("❌ static/admin 里没有 /notion2api 前缀，前端没按子路径构建。")

    binary = DIST / BINARY_NAME
    if not a.no_compile:
        binary = compile_binary()
    elif not binary.is_file():
        raise SystemExit("❌ --no-compile 但 dist/notion2api 不存在，先正常跑一次。")

    dep = _load_deploy()
    print(f"==> 连接 {dep.HOST} ...")
    ssh = dep._connect()

    _run(ssh, f"mkdir -p {REMOTE}/app {REMOTE}/config {REMOTE}/data/notion_accounts")
    print(f"==> 目录就绪：{REMOTE}")

    # ---- 密钥（首次生成后不再覆盖）----
    existing_env = _run(ssh, f"cat {REMOTE}/.env 2>/dev/null || true")[0]
    gate_secret = ""
    for line in existing_env.splitlines():
        if line.startswith("N2A_GATE_SECRET="):
            gate_secret = line.split("=", 1)[1].strip()
    existing_cfg = _run(ssh, f"cat {REMOTE}/config/config.json 2>/dev/null || true")[0]
    api_key = ""
    admin_password = ""
    if existing_cfg:
        try:
            _ec = json.loads(existing_cfg)
            api_key = (_ec.get("api_key") or "").strip()
            admin_password = (_ec.get("admin", {}).get("password") or "").strip()
        except Exception:
            pass
    if not gate_secret:
        gate_secret = secrets.token_urlsafe(36)
    if not api_key or api_key == "change-me-openai-key":
        api_key = "sk-n2a-" + secrets.token_urlsafe(30)
    if not admin_password:
        admin_password = secrets.token_urlsafe(24)

    # ---- 上传 ----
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

    # ---- 配置 ----
    cfg = json.loads((SRC / "config.docker.json").read_text(encoding="utf-8"))
    cfg["api_key"] = api_key
    cfg["admin"]["password"] = admin_password
    cfg["admin"]["token_ttl_hours"] = 24 * 30
    cfg["host"] = "0.0.0.0"
    cfg["port"] = 8787
    # 新模型自动并入的入口：把 Notion 当前返回的 models 信封丢到这个文件，
    # 重启即合并进模型注册表（见 app/models.go: extractProbeModelDefinitions）。
    cfg["probe_json"] = "/app/data/models_probe.json"
    cfg.setdefault("models", [])
    cfg.setdefault("model_aliases", {})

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
    print("==> 配置已写入（config.json / .env / docker-compose.yml）")

    # ---- 组装镜像并起容器（服务器零编译）----
    print("==> docker compose up -d --build（仅 COPY，无编译）...")
    o, e = _run(ssh, f"cd {REMOTE} && docker compose up -d --build 2>&1 | tail -20",
                timeout=900)
    print("\n".join("    " + ln for ln in (o + e).strip().splitlines()[-20:]))

    print("==> 等待 /healthz ...")
    ok = False
    for _ in range(30):
        o, _ = _run(ssh, "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/healthz")
        if o.strip() == "200":
            ok = True
            break
        time.sleep(2)
    print("    healthz = %s" % ("200 ✅" if ok else "未就绪 ❌"))

    o, _ = _run(ssh, "docker ps --filter name=notion2api --format '{{.Status}} | {{.Ports}}'")
    print("    容器：" + o.strip())
    if not ok:
        o, _ = _run(ssh, "docker logs notion2api 2>&1 | tail -25")
        print("---- 容器日志 ----\n" + o)

    ssh.close()
    print("\n==> 完成")
    print(f"    healthz={ok}    api_key={api_key}")
    print(f"    门禁密钥（Caddy 侧 header_up 要用）：见 {REMOTE}/.env")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

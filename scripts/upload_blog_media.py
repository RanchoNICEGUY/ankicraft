#!/usr/bin/env python3
"""把博客配图（blog_media/*.webp）批量上传到阿里云 OSS。

为什么单独一个脚本、而不是塞进 deploy.py
----------------------------------------
图片是「一次性产物」：内容哈希命名 → 同名即同内容 → 上传过就永远不用再传。
放进每次部署都跑的 deploy.py 会白白消耗 API 调用；独立成脚本可以反复跑、
只在有新图时才真正上传（已存在的直接跳过）。

需要的环境变量（放在 .env，deploy.py 的 ENV_KEYS 会同步到服务器）
----------------------------------------------------------------
  OSS_ENDPOINT          https://oss-cn-beijing.aliyuncs.com   （按你的 bucket 地域改）
  OSS_BUCKET            例如 adsaf2
  OSS_PREFIX            对象前缀，默认 blog-img（最终 URL = <endpoint 域>/<prefix>/<hash>.webp）
  OSS_ACCESS_KEY_ID     ↓ 下面两条都可以不填 —— 会自动回落到 .env 里已有的
  OSS_ACCESS_KEY_SECRET   ALIYUN_ACCESS_KEY_ID / ALIYUN_ACCESS_KEY_SECRET

密钥复用说明
------------
本项目 .env 里早就有 ALIYUN_ACCESS_KEY_ID/SECRET（邮件在用），实测它对 adsaf2
有完整读写权限。所以这里**不再单独存一份 OSS 密钥** —— 少一处明文 secret，
少一个需要轮换的地方。只有当你要换成权限更小的 RAM 子账号时，才显式填 OSS_*。

⚠️ 不要在这里填阿里云「主账号」AccessKey：主账号 key 能操作整个账号
（计费、开机器、删资源），泄露代价远大于它省下的那点配置时间。
要收窄就建 RAM 子账号，只授 oss:PutObject/GetObject/ListObjects 到本 bucket。

跑法
----
  .venv/bin/python scripts/upload_blog_media.py            # 增量上传
  .venv/bin/python scripts/upload_blog_media.py --dry-run   # 只统计不传
  .venv/bin/python scripts/upload_blog_media.py --check     # 抽样校验线上可访问

上传完成后，把 BLOG_IMG_BASE 设成
  https://<bucket>.<endpoint 去掉 https://>/<prefix>
（脚本结尾会直接打印这一行，复制进 .env 即可）
"""
from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MEDIA_DIR = ROOT / "blog_media"

CACHE_HEADER = "public, max-age=31536000, immutable"
WORKERS = 16


def _load_env() -> dict:
    """先读真实环境变量，缺的再从 .env 补（不覆盖已有的）。"""
    cfg = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("OSS_ENDPOINT", "OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET",
              "OSS_BUCKET", "OSS_PREFIX"):
        if os.getenv(k):
            cfg[k] = os.environ[k]

    # 密钥复用：没显式配 OSS_* 就用 .env 里已有的阿里云密钥（已被邮件链验证可用）。
    # 省掉一份重复明文 secret，也省掉一个要轮换的位置。
    if not cfg.get("OSS_ACCESS_KEY_ID") and cfg.get("ALIYUN_ACCESS_KEY_ID"):
        cfg["OSS_ACCESS_KEY_ID"] = cfg["ALIYUN_ACCESS_KEY_ID"]
        cfg["_KEY_SOURCE"] = "ALIYUN_ACCESS_KEY_ID（复用 .env 既有）"
    if not cfg.get("OSS_ACCESS_KEY_SECRET") and cfg.get("ALIYUN_ACCESS_KEY_SECRET"):
        cfg["OSS_ACCESS_KEY_SECRET"] = cfg["ALIYUN_ACCESS_KEY_SECRET"]
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计，不上传")
    ap.add_argument("--check", action="store_true", help="抽样校验线上可访问后退出")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 张（调试用）")
    args = ap.parse_args()

    cfg = _load_env()
    need = ["OSS_ENDPOINT", "OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET", "OSS_BUCKET"]
    miss = [k for k in need if not cfg.get(k)]
    if miss:
        print("缺少 OSS 配置：" + "、".join(miss))
        print()
        print("请在 .env 里补齐（密钥可不填，会自动复用 ALIYUN_ACCESS_KEY_ID/SECRET）：")
        print("  OSS_ENDPOINT=https://oss-cn-beijing.aliyuncs.com")
        print("  OSS_BUCKET=adsaf2")
        print("  OSS_PREFIX=blog-img")
        return 2

    try:
        import oss2  # type: ignore
        import requests  # type: ignore
    except ImportError:
        print("缺 oss2，先装： .venv/bin/pip install oss2")
        return 2

    # 本机装了代理客户端（HTTP_PROXY/HTTPS_PROXY 指向本地端口），
    # 而 OSS 走的是国内公网、不该绕代理 —— 绕了会被当成境外流量。
    requests.Session.trust_env = False

    endpoint = cfg["OSS_ENDPOINT"].rstrip("/")
    prefix = (cfg.get("OSS_PREFIX") or "blog-img").strip("/")
    bucket_name = cfg["OSS_BUCKET"]

    files = sorted(MEDIA_DIR.glob("*.webp"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"{MEDIA_DIR} 里没有 .webp —— 先跑 scripts/build_blog.py")
        return 2

    total_bytes = sum(f.stat().st_size for f in files)

    # 最终公开 URL 的基址（不带末尾斜杠）
    host = endpoint.split("://", 1)[-1]
    img_base = f"https://{bucket_name}.{host}/{prefix}"
    key_src = cfg.get("_KEY_SOURCE") or "OSS_ACCESS_KEY_ID（显式配置）"

    if args.dry_run:
        print(f"待上传 {len(files)} 张，{total_bytes/1048576:.1f} MB")
        print(f"目标  {bucket_name}/{prefix}/  @ {host}")
        print(f"凭证  {cfg['OSS_ACCESS_KEY_ID'][:8]}…  {key_src}")
        print(f"基址  {img_base}")
        return 0

    auth = oss2.Auth(cfg["OSS_ACCESS_KEY_ID"], cfg["OSS_ACCESS_KEY_SECRET"])
    bucket = oss2.Bucket(auth, endpoint, bucket_name)

    if args.check:
        name = files[0].name
        key = f"{prefix}/{name}"
        url = f"{img_base}/{name}"
        try:
            meta = bucket.head_object(key)
            print(f"带签名 HEAD -> OK  {meta.content_length} B")
        except Exception as e:
            print(f"带签名 HEAD -> FAIL {key}: {e}")
            return 1
        # 关键一步：匿名 GET。博客访客手里没有密钥，带签名能读 ≠ 公众能读。
        # （Aliyun 默认 bucket 是 private，不做这步就等着线上图片全 403。）
        import requests as _rq  # type: ignore
        try:
            r = _rq.get(url, timeout=20)
            print(f"匿名 GET   -> {r.status_code} {r.headers.get('Content-Type')} {len(r.content)} B")
            print(f"             {url}")
            if r.status_code != 200:
                print("🔴 匿名读不通 —— 去查对象 ACL（应为 public-read）/ bucket 策略")
                return 1
        except Exception as e:
            print(f"匿名 GET   -> 异常 {e}")
            return 1
        return 0

    # ---- 增量：已存在的直接跳过（文件名=内容哈希，存在即同内容）----
    print(f"凭证  {cfg['OSS_ACCESS_KEY_ID'][:8]}…  {key_src}")
    print(f"扫描 OSS 上已有对象（{prefix}/）…")
    existing: set[str] = set()
    try:
        for obj in oss2.ObjectIterator(bucket, prefix=f"{prefix}/"):
            existing.add(obj.key.rsplit("/", 1)[-1])
    except Exception as e:
        print(f"列举对象失败（首次上传前缀不存在属正常）：{e}")

    todo = [f for f in files if f.name not in existing]
    print(f"本地 {len(files)} 张 / 线上已有 {len(existing & {f.name for f in files})} 张 / "
          f"待传 {len(todo)} 张（{sum(f.stat().st_size for f in todo)/1048576:.1f} MB）")
    if not todo:
        print("已是最新，无需上传。")
        print(f"\nBLOG_IMG_BASE={img_base}")
        return 0

    ok = 0
    failed: list[str] = []

    def _put(p: Path) -> str:
        with p.open("rb") as fh:
            bucket.put_object(
                f"{prefix}/{p.name}", fh,
                headers={
                    "Cache-Control": CACHE_HEADER,
                    "Content-Type": "image/webp",
                    # 只把「对象」放开成公共读，bucket ACL 维持 private。
                    # 理由：bucket 若设成 public-read，阿里云同时允许匿名列对象
                    # （GetBucket），等于把全部 2000+ 个文件名摊开。对象级 ACL
                    # 优先级高于 bucket ACL，既能公开单张图，又不暴露清单。
                    "x-oss-object-acl": "public-read",
                },
            )
        return p.name

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(_put, p): p.name for p in todo}
        for i, fu in enumerate(as_completed(futs), 1):
            name = futs[fu]
            try:
                fu.result()
                ok += 1
            except Exception as e:
                failed.append(f"{name}: {e}")
            if i % 100 == 0 or i == len(todo):
                print(f"  [{i}/{len(todo)}] 成功 {ok}，失败 {len(failed)}")

    print()
    print(f"上传完成：{ok}/{len(todo)} 成功。")
    if failed:
        print("失败清单（前 10）：")
        for x in failed[:10]:
            print("  -", x)

    print()
    print("把下面这行加进 .env（deploy.py 会同步到服务器）：")
    print(f"BLOG_IMG_BASE={img_base}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())

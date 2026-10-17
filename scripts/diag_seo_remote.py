#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""远程巡检：在服务器侧测量页面真实响应时间与容器状态。

为什么需要它
------------
本机到线上会被 FlClash/TUN 干扰，curl 出来的 9–15 秒是假象（服务器实测 4–33ms）。
要判断线上是否真的慢，只能站在服务器上量——这个脚本就是干这件事的。

用法：
    .venv/bin/python scripts/diag_seo_remote.py            # 默认巡检
    .venv/bin/python scripts/diag_seo_remote.py /learn /faq  # 指定路径

注意：容器里**没有 curl**，所以页面探测是在宿主机上打 127.0.0.1:8000，
并带上 `-H 'Host: www.lanche.website'`（否则 Caddy 之外的 Host 判断会走别的分支）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
CONTAINER = "anki-card-platform"

DEFAULT_PATHS = [
    "/", "/AI-Anki", "/learn", "/compare", "/use", "/faq", "/collections",
    "/learn/anki-import-apkg", "/compare/anki-vs-quizlet", "/use/kaoyan",
    "/collections/ielts", "/sitemap.xml", "/llms.txt",
]


def _load_deploy():
    """复用 deploy.py 的连接逻辑（密钥优先、强制绑物理网卡绕开 TUN）。

    用 exec 而不是 import：deploy.py 顶层会直接跑 main()，import 会触发一次真实部署。
    """
    src = open(os.path.join(HERE, "deploy.py"), encoding="utf-8").read()
    ns = {"__name__": "deploy_lib", "__file__": os.path.join(HERE, "deploy.py")}
    exec(compile(src, "deploy.py", "exec"), ns)  # noqa: S102
    return ns["_connect"]


def main() -> int:
    paths = sys.argv[1:] or DEFAULT_PATHS
    ssh = _load_deploy()()

    loop = "".join(
        f"printf '%-30s ' {p}; "
        f"curl -s -o /dev/null -w '%{{http_code}} %{{time_total}}s\\n' "
        f"-H 'Host: www.lanche.website' http://127.0.0.1:8000{p}; "
        for p in paths
    )
    checks = [
        ("容器状态", "docker ps --format '{{.Names}} {{.Status}}' | grep -v mail-relay"),
        ("主机负载", "uptime; free -m | sed -n 2p"),
        ("页面实测（服务器侧）", loop),
        ("web 错误日志", "docker logs --tail 40 " + CONTAINER + " 2>&1 | grep -iE 'error|traceback|exception' | tail -15 || echo 无错误"),
    ]
    for title, cmd in checks:
        print(f"\n===== {title} =====")
        _, out, err = ssh.exec_command(cmd, timeout=180)
        print(out.read().decode(errors="replace").strip())
        e = err.read().decode(errors="replace").strip()
        if e:
            print("[stderr]", e[:800])
    ssh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

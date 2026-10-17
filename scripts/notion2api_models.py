#!/usr/bin/env python3
"""Notion2API 模型清单管理：加/删/看模型，**不需要重新构建镜像**。

为什么能做到免重建：
    app/models.go 的 buildModelRegistry() 按顺序合并三个来源 ——
      1. builtinModelDefinitions()  硬编码的内置清单（上游随版本更新）
      2. probe_json 指向的文件里的 models 信封（自动并入 Notion 当前给的全部模型）
      3. cfg.Models（= config.json 的 models[]，**这一层归我们管**）
    第 3 层是配置，改完重启容器即生效。

🔴 关键约束：每个模型都需要 Notion 侧的**内部代号**（notion_model，形如
   apricot-sorbet-medium）。这个名字只有登录后的 Notion 客户端会下发，不能猜、
   也不能靠模型对外的名字推。获取方式：
   · 浏览器登录 Notion → 打开 AI 面板 → DevTools Network 里找返回
     `{"models":[{"model":…,"modelMessage":…,"workflow":{"finalModelName":…}}]}`
     的那条响应，把它整段存成 JSON 文件；
   · 把文件放到服务器 /opt/notion2api/data/models_probe.json（config 的
     probe_json 已指向它）→ 重启容器 → 里面所有模型自动并入，连 codename
     都不用抄。
   —— 这是「支持新出的模型」最省事的路子：上游一上新，重抓一次就行。

用法：
    .venv/bin/python scripts/notion2api_models.py --list
    .venv/bin/python scripts/notion2api_models.py --add opus-4.8 "Opus 4.8" \\
        --notion-model some-codename --family anthropic --group intelligent --alias opus48
    .venv/bin/python scripts/notion2api_models.py --remove opus-4.8
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
REMOTE = "/opt/notion2api"
CFG_PATH = f"{REMOTE}/config/config.json"


def connect():
    spec = importlib.util.spec_from_file_location("dep", PROJ / "scripts" / "deploy.py")
    dep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dep)
    return dep._connect()


def run(ssh, cmd, timeout=180):
    _, out, err = ssh.exec_command(cmd, timeout=timeout)
    return out.read().decode(errors="replace"), err.read().decode(errors="replace")


def read_cfg(ssh) -> dict:
    o, _ = run(ssh, f"cat {CFG_PATH}")
    if not o.strip():
        raise SystemExit(f"❌ 读不到 {CFG_PATH}")
    return json.loads(o)


def write_cfg(ssh, cfg: dict) -> None:
    sftp = ssh.open_sftp()
    with sftp.open(CFG_PATH, "w") as f:
        f.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    sftp.close()
    run(ssh, f"chmod 600 {CFG_PATH}")


def restart_and_show(ssh) -> None:
    # 🔴 必须 restart，不能只 up -d：config.json 是**只读挂载的文件**，
    #    改它的内容不会让 compose 认为服务定义变了，`up -d` 会直接跳过重建，
    #    容器里跑的仍是启动时读进内存的旧配置（实测第一次就是这么「没生效」的）。
    o, e = run(ssh, f"cd {REMOTE} && docker compose restart notion2api 2>&1 | tail -3")
    print((o + e).strip())
    import time
    for _ in range(20):
        c, _ = run(ssh, "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/healthz")
        if c.strip() == "200":
            break
        time.sleep(1)
    models = live_models(ssh)
    print(f"==> 生效模型 {len(models)} 个：")
    for m in models:
        print("    " + m)


def live_models(ssh) -> list:
    o, _ = run(
        ssh,
        "K=$(sed -n 's/.*\"api_key\"[ ]*:[ ]*\"\\([^\"]*\\)\".*/\\1/p' "
        f"{CFG_PATH} | head -1); "
        "curl -s -H \"Authorization: Bearer $K\" http://127.0.0.1:8787/v1/models")
    try:
        data = json.loads(o)
    except Exception:
        return []
    return sorted(x.get("id", "") for x in data.get("data", []))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="列出生效中的模型")
    ap.add_argument("--add", metavar="ID", help="新增/覆盖一个模型（id）")
    ap.add_argument("--remove", metavar="ID", help="按 id 删除 models[] 里的条目")
    ap.add_argument("--notion-model", default="", help="Notion 内部代号（add 必需）")
    ap.add_argument("--name", default="", help="展示名（缺省用 id）")
    ap.add_argument("--family", default="", help="openai / anthropic / gemini …")
    ap.add_argument("--group", default="", help="fast / intelligent …")
    ap.add_argument("--alias", action="append", default=[], help="别名，可重复")
    a = ap.parse_args()

    ssh = connect()
    try:
        if not (a.add or a.remove):
            ms = live_models(ssh)
            print(f"生效模型 {len(ms)} 个：")
            for m in ms:
                print("  " + m)
            cfg = read_cfg(ssh)
            extra = cfg.get("models") or []
            print(f"\nconfig.models[] 自加条目 {len(extra)} 个：{ [e.get('id') for e in extra] }")
            print(f"probe_json = {cfg.get('probe_json')}")
            return 0

        cfg = read_cfg(ssh)
        entries = cfg.get("models") or []

        if a.remove:
            before = len(entries)
            entries = [e for e in entries if str(e.get("id", "")).strip() != a.remove]
            if len(entries) == before:
                print(f"⚠ models[] 里没有 id={a.remove}（内置清单里的模型删不掉，"
                      f"要屏蔽请改用别的手段）")
            cfg["models"] = entries
            write_cfg(ssh, cfg)
            print(f"==> 已从 models[] 移除 {a.remove}")
            restart_and_show(ssh)
            return 0

        if not a.notion_model:
            raise SystemExit("❌ --add 必须同时给 --notion-model（Notion 内部代号）")
        entry = {
            "id": a.add,
            "name": a.name or a.add,
            "notion_model": a.notion_model,
            "enabled": True,
        }
        if a.family:
            entry["family"] = a.family
        if a.group:
            entry["group"] = a.group
        if a.alias:
            entry["aliases"] = a.alias
        entries = [e for e in entries if str(e.get("id", "")).strip() != a.add] + [entry]
        cfg["models"] = entries
        write_cfg(ssh, cfg)
        print(f"==> 已写入 models[]：{json.dumps(entry, ensure_ascii=False)}")
        restart_and_show(ssh)
        return 0
    finally:
        ssh.close()


if __name__ == "__main__":
    sys.exit(main())

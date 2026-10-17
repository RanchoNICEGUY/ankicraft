#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""idle_wait() 回归测试（真实 socketpair + 命令-响应服务端）。

用 socket.socketpair() 造一对真 socket，一端跑一个「假 IMAP 服务端」，
它真的解析客户端发来的命令行：看到 `IDLE` 回 `+ idling`，
看到 `DONE` 回 `<tag> OK IDLE terminated`，并可在 IDLE 期间按时刻投递事件。
另一端包成假 IMAP 对象喂给 idle_wait()。

比纯 mock 忠实得多：select、makefile('rb')、EOF、半关闭语义都是真的。

覆盖：
  1. 到点正常收尾        → 发 DONE，不抛异常
  2. 收到 EXISTS         → 返回事件，正常收尾
  3. 服务端 BYE          → 不发 DONE，抛 IdleDead
  4. 服务端直接 EOF      → 抛 IdleDead
  5. 心跳空行            → 不算事件，到点正常收尾
  6. 🔴 同连接连跑两轮 IDLE → 第二轮必须仍然可用
     （核心回归：旧实现一次读超时会把 M.file 永久毒化，
       第二轮必然抛 OSError: cannot read from timed out object）

跑法：python3 scripts/test_idle_wait.py
"""

import importlib.util
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mailrelay", ROOT / "mailrelay" / "mailrelay.py")
mr = importlib.util.module_from_spec(spec)
sys.modules["mailrelay"] = mr
spec.loader.exec_module(mr)

# 单个健康轮次允许的墙上时钟上限（秒）。
# IDLE_READ_GRACE 默认 20s：一旦 DONE 收尾的 tag 对不上，收尾就会死等满它。
# 这个预算远小于 20，所以「tag 写错」这一类回归必然被抓出来，
# 而不是静默把单测从 4.8 秒拖成 105 秒。
SPEC_BUDGET = 5.0


class FakeIMAP:
    """把 socketpair 的一端包装成 imaplib 的最小接口（取流方式与 imaplib 一致）。"""
    def __init__(self, sock, tag=b"A001"):
        self.sock = sock
        self.file = sock.makefile("rb")
        self._tag = tag
        self.sent = []

    def _new_tag(self):
        return self._tag

    def send(self, data):
        self.sent.append(data)
        self.sock.sendall(data)

    def readline(self):
        return self.file.readline()

    def done_sent(self):
        return any(b"DONE" in s for s in self.sent)


def start_server(srv, during=()):
    """假 IMAP 服务端：解析命令并回应；during=[(秒, bytes|None)] 是 IDLE 期间的事件。

    bytes=None 表示「到点就把连接掐掉」，用来模拟服务端断连。
    """
    def run():
        buf = b""
        timers = []
        idle_tag = b"A001"          # 最近一次 IDLE 命令的 tag
        try:
            while True:
                srv.settimeout(0.02)
                timed_out = False
                try:
                    chunk = srv.recv(4096)
                except socket.timeout:
                    chunk = b""
                    timed_out = True
                except OSError:
                    return
                if not chunk:
                    # 🔴 EOF（对端已关）必须 return。
                    #    旧代码这里只有一句 `if not chunk and buf == b"": pass`，
                    #    于是 EOF 之后 recv 每次立刻返回 b""（不抛 timeout），
                    #    线程变成**满速空转**的死循环 —— 单测跑完还挂着这些
                    #    占满 CPU 的僵尸线程。用 timed_out 区分「读超时」与「EOF」。
                    if not timed_out:
                        return
                else:
                    buf += chunk
                    while b"\r\n" in buf:
                        line, buf = buf.split(b"\r\n", 1)
                        up = line.upper()
                        tag = line.split(b" ")[0] if line else b"A001"
                        if up.endswith(b"IDLE"):
                            idle_tag = tag
                            srv.sendall(b"+ idling\r\n")
                            now = time.time()
                            timers = [(now + d, dat) for d, dat in during]
                        elif up == b"DONE":
                            # 🔴 必须回**IDLE 命令的 tag**，不是 DONE 自己这一行
                            #    的首字段。真实服务端回的是
                            #    `<IDLE 的 tag> OK IDLE terminated`。
                            #    旧假服务端用 tag = line.split(" ")[0] 取到 "DONE"，
                            #    回成 `DONE OK IDLE terminated`，_idle_done 里
                            #    tag 对不上就一直等满 IDLE_READ_GRACE(20s) ——
                            #    整个单测因此从 ~7 秒膨胀到 105 秒（实测）。
                            srv.sendall(idle_tag + b" OK IDLE terminated\r\n")

                now = time.time()
                due = [t for t in timers if t[0] <= now]
                timers = [t for t in timers if t[0] > now]
                for _, dat in due:
                    if dat is None:
                        srv.close()
                        return
                    srv.sendall(dat)
        except OSError:
            return

    threading.Thread(target=run, daemon=True).start()


def close_pair(*socks):
    for x in socks:
        try:
            x.close()
        except OSError:
            pass


def run_case(name, during, timeout, expect_dead, expect_events=False):
    c, s = socket.socketpair()
    start_server(s, during)
    M = FakeIMAP(c)
    died, err, events = False, "", []
    t0 = time.time()
    try:
        events = mr.idle_wait(M, timeout=timeout)
    except mr.IdleDead as e:
        died, err = True, str(e)
    except Exception as e:                                   # noqa: BLE001
        err = "未预期异常 %s: %s" % (type(e).__name__, e)
    elapsed = time.time() - t0

    ok = died == expect_dead
    if not ok:
        err = err or "dead 期望 %s 实得 %s" % (expect_dead, died)
    if expect_dead and M.done_sent():
        ok, err = False, "连接已死却仍发了 DONE"
    if not expect_dead and not M.done_sent():
        ok, err = False, err or "连接健康却没发 DONE"
    if expect_events and not events:
        ok, err = False, err or "期望收到事件但 events 为空"
    # 🔴 速度回归守卫：收尾时如果服务端回的 tag 对不上，_idle_done 会白等满
    #    IDLE_READ_GRACE(20s) 才返回。健康轮次必须远快于它。
    if not expect_dead and elapsed > SPEC_BUDGET:
        ok, err = False, err or (
            "耗时 %.1fs 超过预算 %.1fs —— 多半是 DONE 收尾的 tag 对不上，"
            "在死等 IDLE_READ_GRACE" % (elapsed, SPEC_BUDGET))

    print("  %-26s %s  dead=%-5s DONE=%-5s events=%d  %5.1fs  %s"
          % (name, "PASS" if ok else "FAIL", died, M.done_sent(), len(events),
             elapsed, err))
    close_pair(c, s)
    return ok


def run_two_cycles():
    """🔴 核心回归：同一连接连跑两轮 IDLE（静默到点 × 2）。"""
    c, s = socket.socketpair()
    start_server(s, [])
    M = FakeIMAP(c)
    ok, detail = True, ""
    t0 = time.time()
    try:
        e1 = mr.idle_wait(M, timeout=1)
        e2 = mr.idle_wait(M, timeout=1)
        if e1 or e2:
            ok, detail = False, "静默轮次不应产生事件"
    except Exception as e:                                   # noqa: BLE001
        ok, detail = False, "%s: %s" % (type(e).__name__, e)
    elapsed = time.time() - t0
    if ok and elapsed > SPEC_BUDGET * 2:
        ok, detail = False, "两轮共耗时 %.1fs，超预算" % elapsed
    print("  %-26s %s  %5.1fs  %s"
          % ("同连接连跑两轮 IDLE", "PASS" if ok else "FAIL", elapsed, detail))
    close_pair(c, s)
    return ok


def main():
    print("== idle_wait 回归（真实 socketpair） ==")
    results = [
        run_case("到点正常收尾", [], timeout=1,
                 expect_dead=False),
        run_case("收到 EXISTS", [(0.2, b"* 3 EXISTS\r\n")], timeout=3,
                 expect_dead=False, expect_events=True),
        run_case("服务端 BYE", [(0.2, b"* BYE logging out\r\n")], timeout=3,
                 expect_dead=True),
        run_case("服务端 EOF", [(0.2, None)], timeout=3,
                 expect_dead=True),
        run_case("心跳空行后到点", [(0.2, b"\r\n")], timeout=1,
                 expect_dead=False),
        run_two_cycles(),
    ]
    print("-" * 70)
    if all(results):
        print("全部 %d 项通过" % len(results))
        return 0
    print("%d 项失败" % results.count(False))
    return 1


if __name__ == "__main__":
    sys.exit(main())

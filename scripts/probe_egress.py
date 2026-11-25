#!/usr/bin/env python3
"""probe_egress.py — 用一条出口做一次真实 Step1（假域名，不收信），判断能否用于注册。

    python scripts/probe_egress.py socks5h://127.0.0.1:9001
退出码: 0=可用(2026) / 2=Kasada 未就绪 / 3=被拒 / 4=参数错误
"""
import os
import secrets
import sys

# 允许从 scripts/ 目录运行（把仓库根目录加进 sys.path）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from twreg.ruyi import RuyiSession  # noqa: E402


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    proxy = sys.argv[1] if len(sys.argv) > 1 else None
    if proxy and proxy.strip().lower() in ("direct", "none", "-", "off"):
        proxy = None
    rnd = secrets.token_hex(4)
    # 随机假域名：Twitch 不校验 MX，Step1 会返回 2026，且不产生收信等待
    payload = {"username": f"pb{rnd}", "password": "Test1234567890ab",
               "email": f"pb{rnd}@t{rnd}xq9.com",
               "birthday": {"day": 15, "month": 6, "year": 1995, "isOver18": True},
               "email_verification_enabled": False,
               "client_id": "kimne78kx3ncx6brgo4mv6wki5h1ko", "is_password_guide": "nist"}
    sess = RuyiSession(proxy=proxy)
    if not sess.open(ready_timeout=30):
        print(f"PROBE FAIL kpsdk_not_ready proxy={proxy}", flush=True)
        return 2
    r = sess.register(payload, timeout=40)
    sess.close()
    body = str(r.get("body") or "")
    ok = "2026" in body
    print(f"PROBE {'OK' if ok else 'FAIL'} status={r.get('status')} body={body[:160]}", flush=True)
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())

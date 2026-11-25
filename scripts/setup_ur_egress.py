#!/usr/bin/env python3
"""setup_ur_egress.py — 校验 URnetwork 托管代理，导出 EGRESS_LIST

URnetwork（ur.io）在 https://ur.io/app/proxies 创建的代理有两种 URL：

    HTTPS 代理:  https://<token>.<host>:<port>          （token 在主机名里）
    SOCKS5 代理: socks5h://<token>:x@<host>:<port>      （token 是用户名，密码随便）

把多个代理 URL 用逗号或换行写进 secret `UR_PROXIES`，本脚本会逐个验证
"能否通过它访问 Twitch"，把可用的写成 EGRESS_LIST（run_ruyi.py 按 worker 轮流绑定）。

用法:
    UR_PROXIES="socks5h://t1:x@h:1080,socks5h://t2:x@h:1080" python scripts/setup_ur_egress.py
退出码: 0=至少一条可用 / 1=全部不可用 / 2=没配置
"""
import os
import re
import sys
import time

import requests
from loguru import logger

TARGETS = ("https://www.twitch.tv/", "https://api.ipify.org")
IP_TARGETS = ("https://api.ipify.org", "https://ifconfig.me/ip")


def probe(url: str, timeout: int = 15) -> bool:
    proxies = {"http": url, "https": url}
    for target in TARGETS:
        try:
            r = requests.get(target, proxies=proxies, timeout=timeout, allow_redirects=True)
            if 200 <= r.status_code < 400:
                return True
        except Exception:
            continue
    return False


def exit_ip(url: str, timeout: int = 12) -> str:
    proxies = {"http": url, "https": url}
    for target in IP_TARGETS:
        try:
            r = requests.get(target, proxies=proxies, timeout=timeout)
            if r.ok and r.text.strip():
                return r.text.strip()[:64]
        except Exception:
            continue
    return "?"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logger.remove()
    logger.add(sys.stderr, format="<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | <level>{message}</level>")

    raw = os.getenv("UR_PROXIES", "") or ""
    urls = [x.strip() for x in re.split(r"[,\r\n]+", raw) if x.strip()]
    if not urls:
        logger.error("没有配置 UR_PROXIES（逗号或换行分隔的 ur.io 代理 URL）")
        return 2

    logger.info(f"待验证 UR 代理: {len(urls)} 条")
    ok = []
    for i, url in enumerate(urls):
        # URL 里有 token，日志里打码
        masked = re.sub(r"//([^@:/]+)(:[^@/]*)?@", r"//***@", url)
        masked = re.sub(r"//([^.]+)\.", r"//***.", masked)
        t0 = time.time()
        if probe(url):
            ip = exit_ip(url)
            ok.append(url)
            logger.success(f"[{i + 1}/{len(urls)}] OK  {masked}  exit={ip}  ({time.time() - t0:.1f}s)")
        else:
            logger.warning(f"[{i + 1}/{len(urls)}] FAIL {masked}  ({time.time() - t0:.1f}s)")

    if not ok:
        logger.error("UR 代理全部不可用")
        return 1

    joined = ",".join(ok)
    logger.info(f"可用 UR 出口: {len(ok)} 条（worker 按 id 轮流绑定）")
    print(f"EGRESS_LIST={joined}")
    if os.getenv("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
            f.write(f"EGRESS_LIST={joined}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

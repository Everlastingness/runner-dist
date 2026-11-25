"""Egress helpers: per-worker proxy selection, liveness and UR rotation."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Optional

import requests
from loguru import logger
from urllib3 import disable_warnings

disable_warnings()

UR_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ur_socks.sh"
IP_TARGETS = ("https://api.ipify.org", "https://ifconfig.me/ip")


def proxy_for_worker(settings, wid: int) -> Optional[str]:
    pool = settings.egress_list or ((settings.proxy,) if settings.proxy else ())
    if not pool:
        return None
    return pool[wid % len(pool)]


def proxy_port(proxy: Optional[str]) -> Optional[int]:
    match = re.search(r"127\.0\.0\.1:(\d+)", proxy or "")
    return int(match.group(1)) if match else None


def proxy_alive(proxy: Optional[str], timeout: int = 8) -> bool:
    """True when the proxy answers an IP lookup; direct (None) is always alive."""
    if not proxy:
        return True
    session = requests.Session()
    session.trust_env = False
    session.verify = False
    try:
        for url in IP_TARGETS:
            try:
                response = session.get(
                    url, proxies={"http": proxy, "https": proxy}, timeout=timeout)
                if response.ok and (response.text or "").strip():
                    return True
            except Exception:
                continue
        return False
    finally:
        session.close()


def rotate_ur_egress(proxy: Optional[str], slot: int, timeout: int = 300) -> bool:
    """Call scripts/ur_socks.sh rotate <port> <slot> for a UR socks egress."""
    port = proxy_port(proxy)
    if port is None or not UR_SCRIPT.is_file():
        return False
    try:
        result = subprocess.run(
            ["bash", str(UR_SCRIPT), "rotate", str(port), str(slot)],
            capture_output=True, text=True, timeout=timeout,
        )
        for line in ((result.stdout or "") + (result.stderr or "")).strip().splitlines()[-6:]:
            logger.warning(f"[rotate] {line}")
        return result.returncode == 0
    except Exception as exc:
        logger.warning(f"[rotate] port {port} 失败: {type(exc).__name__}: {exc}")
        return False

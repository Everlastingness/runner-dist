"""Shared VPNGate / URnetwork blacklist and whitelist via the self-hosted API.

State contract per provider (`vpngate`, `ur`):
  {
    "blacklist": {"<ip>": {"failures": 4, "until": "<iso|null>", "last": "<iso>"}},
    "whitelist": {"<ip>": {"until": "<iso>", "last": "<iso>"}},
    "updated_at": "<iso>"
  }

Rules:
  * failed node switch reports the IP; 5 reports -> 48h blacklist
  * one successful registration whitelists the IP for 24h
  * an active whitelist always wins: the IP cannot be blacklisted
  * filtering reads the newest state before each provider pool build

The server (server/egress_list_api.py) owns the counters and atomic writes;
this module only reads and posts reports.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import os
from typing import Optional

import requests
from loguru import logger

DEFAULT_API_URL = "http://194.36.85.43:8787"
FAIL_LIMIT = 5
BLACKLIST_HOURS = 48
WHITELIST_HOURS = 24
PROVIDERS = ("vpngate", "ur")


def _api_url() -> str:
    return (os.getenv("EGRESS_LIST_API_URL") or DEFAULT_API_URL).rstrip("/")


def _token() -> str:
    return (os.getenv("EGRESS_LIST_API_TOKEN")
            or os.getenv("EGRESS_LIST_TOKEN")
            or "").strip()


def _headers() -> dict:
    return {"X-API-Key": _token(), "Content-Type": "application/json"}


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.proxies = {"http": None, "https": None}
    return session


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(value: _dt.datetime) -> str:
    return value.astimezone(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse(value) -> Optional[_dt.datetime]:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = _dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_dt.timezone.utc)
        return parsed.astimezone(_dt.timezone.utc)
    except Exception:
        return None


def _empty() -> dict:
    return {"blacklist": {}, "whitelist": {}, "updated_at": _iso(_now())}


def _active(entry: Optional[dict], now: _dt.datetime) -> bool:
    if not isinstance(entry, dict):
        return False
    until = _parse(entry.get("until"))
    return bool(until and until > now)


def is_blocked(state: dict, ip: str, now: Optional[_dt.datetime] = None) -> bool:
    """Whitelist wins; otherwise an unexpired blacklist blocks the IP."""
    now = now or _now()
    black = (state.get("blacklist") or {}).get(ip)
    white = (state.get("whitelist") or {}).get(ip)
    if _active(white, now):
        return False
    return _active(black, now)


def filter_nodes(nodes: list[dict], state: dict) -> tuple[list[dict], int]:
    now = _now()
    kept, skipped = [], 0
    for node in nodes:
        if is_blocked(state, node.get("ip", ""), now):
            skipped += 1
            continue
        kept.append(node)
    return kept, skipped


def record_failure(state: dict, ip: str,
                   now: Optional[_dt.datetime] = None,
                   label: str = "egress") -> tuple[bool, str]:
    """Pure local implementation used by unit tests (server owns real state)."""
    now = now or _now()
    if not ip:
        return False, "no_ip"
    try:
        ipaddress.ip_address(str(ip))
    except Exception:
        return False, "invalid_ip"
    white = (state.get("whitelist") or {}).get(ip)
    if _active(white, now):
        return False, "whitelisted"

    blacklist = state.setdefault("blacklist", {})
    entry = blacklist.setdefault(ip, {"failures": 0, "until": None})
    if _active(entry, now):
        return False, "already_blacklisted"

    entry["failures"] = int(entry.get("failures") or 0) + 1
    entry["last"] = _iso(now)
    if entry["failures"] >= FAIL_LIMIT:
        entry["failures"] = 0
        entry["until"] = _iso(now + _dt.timedelta(hours=BLACKLIST_HOURS))
        logger.warning(f"{label} 黑名单: {ip} 累计 {FAIL_LIMIT} 次失败 → "
                       f"{BLACKLIST_HOURS}h")
        return True, "blacklisted"
    logger.info(f"{label} 失败上报: {ip} {entry['failures']}/{FAIL_LIMIT}")
    return False, "counted"


def record_success(state: dict, ip: str,
                   now: Optional[_dt.datetime] = None,
                   label: str = "egress") -> None:
    if not ip:
        return
    now = now or _now()
    whitelist = state.setdefault("whitelist", {})
    whitelist[ip] = {"until": _iso(now + _dt.timedelta(hours=WHITELIST_HOURS)),
                     "last": _iso(now)}
    (state.get("blacklist") or {}).pop(ip, None)
    logger.info(f"{label} 白名单: {ip} {WHITELIST_HOURS}h")


# ------------------------------------------------------------------------ HTTP
def _endpoint(provider: str, action: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError(f"unknown egress provider: {provider}")
    return f"{_api_url()}/api/{action}/{provider}"


def fetch_state(provider: str) -> dict:
    try:
        session = _session()
        try:
            resp = session.get(_endpoint(provider, "state"),
                               headers=_headers(), timeout=12)
        finally:
            session.close()
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
        logger.warning(f"{provider} 名单读取失败 HTTP {resp.status_code}: "
                       f"{resp.text[:120]}")
    except Exception as exc:
        logger.warning(f"{provider} 名单读取失败: {type(exc).__name__}: {exc}")
    return _empty()


def report_failure(provider: str, ip: str) -> None:
    if not ip:
        return
    try:
        ipaddress.ip_address(str(ip))
    except Exception:
        return
    try:
        session = _session()
        try:
            resp = session.post(_endpoint(provider, "failure"),
                                headers=_headers(), json={"ip": ip}, timeout=15)
        finally:
            session.close()
        if resp.status_code == 200:
            body = resp.json()
            logger.info(f"{provider} 失败上报: {ip} -> {body.get('reason')}")
        else:
            logger.warning(f"{provider} 失败上报 HTTP {resp.status_code}: "
                           f"{resp.text[:120]}")
    except Exception as exc:
        logger.warning(f"{provider} 失败上报异常: {type(exc).__name__}: {exc}")


def report_success(provider: str, ip: str) -> None:
    if not ip:
        return
    try:
        ipaddress.ip_address(str(ip))
    except Exception:
        return
    try:
        session = _session()
        try:
            resp = session.post(_endpoint(provider, "success"),
                                headers=_headers(), json={"ip": ip}, timeout=15)
        finally:
            session.close()
        if resp.status_code == 200:
            logger.info(f"{provider} 白名单: {ip}")
        else:
            logger.warning(f"{provider} 白名单上报 HTTP {resp.status_code}: "
                           f"{resp.text[:120]}")
    except Exception as exc:
        logger.warning(f"{provider} 白名单上报异常: {type(exc).__name__}: {exc}")

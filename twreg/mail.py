"""Temporary mailbox client (everlastingness Temp Email API + legacy niceidc)."""

from __future__ import annotations

import os
import random
import re
import secrets
import threading
import time
from typing import Callable, Optional

import requests
from loguru import logger
from urllib3 import disable_warnings

disable_warnings()

_CODE_RE = re.compile(r"\b(\d{6})\b")

# outlook.tw throttles mailbox creation per source IP; every worker shares the
# same protocol-level cooldown so three threads don't extend the block.
_OUTLOOK_LOCK = threading.Lock()
_OUTLOOK_BLOCK_UNTIL = 0.0
_OUTLOOK_RETRIES = max(1, int(os.getenv("OUTLOOK_CREATE_RETRIES", "3") or 3))
_OUTLOOK_WAIT = max(10, int(os.getenv("OUTLOOK_RATE_WAIT", "60") or 60))

# The short-domain pool refills on natural minute boundaries. Retry at the
# start of the next minute instead of sleeping for the server's retry_after.
_SHORT_RETRIES = max(1, int(os.getenv("SHORT_CREATE_RETRIES", "6") or 6))


def seconds_to_next_minute(now: Optional[float] = None) -> float:
    """Seconds until the next wall-clock minute (at least 1s)."""
    ts = time.time() if now is None else now
    return max(1.0, 60.0 - (ts % 60.0))


def resolve_domain(domain: str) -> str:
    """`*.example.com` -> random `<10 hex>.example.com`; anything else verbatim."""
    d = (domain or "").strip()
    if d.startswith("*."):
        return f"{secrets.token_hex(5)}.{d[2:]}"
    return d


class MailClient:
    def __init__(self, api_url: str, default_domain: str = "*.olsbvgq.shop",
                 api_key: str = "", poll_interval: float = 1.0, timeout: int = 15,
                 cookies: Optional[dict] = None,
                 mailbox_factory: Optional[Callable[[], tuple[str, dict]]] = None,
                 short_api: bool = True):
        self.api_url = api_url.rstrip("/")
        self.default_domain = default_domain
        self.api_key = (api_key or "").strip()
        self.poll_interval = poll_interval
        self.timeout = timeout
        self._mailbox_factory = mailbox_factory
        self._short_api = short_api
        self._short_seen: set[str] = set()
        self._cached_address: Optional[tuple[str, str]] = None
        self._session = requests.Session()
        self._session.verify = False
        if cookies:
            self._apply_cookies(cookies)

    def _apply_cookies(self, cookies: dict) -> None:
        from urllib.parse import urlparse
        host = urlparse(self.api_url).hostname or ""
        for name, value in cookies.items():
            self._session.cookies.set(name, value, domain=host, path="/")

    def reset_address(self) -> None:
        """Drop the cached outlook mailbox before the next account attempt."""
        self._cached_address = None
        self._short_seen.clear()

    def _short(self) -> bool:
        url = self.api_url.lower()
        return (self._short_api and not self._outlook()
                and ("mail.minecraft.fashion" in url or "mail.niceidc.cn" in url))

    def _post(self, url: str, payload: dict, headers: Optional[dict] = None) -> Optional[dict]:
        try:
            resp = self._session.post(url, json=payload, headers=headers,
                                      timeout=self.timeout)
            if resp.status_code not in (200, 201):
                logger.warning(f"Mail POST {url} => HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            return resp.json()
        except Exception as exc:
            logger.warning(f"Mail POST error: {exc}")
            return None

    def _get(self, url: str, timeout: int = 15,
             headers: Optional[dict] = None) -> Optional[dict]:
        try:
            resp = self._session.get(url, timeout=timeout, headers=headers)
            if resp.status_code != 200:
                logger.warning(f"Mail GET {url} => HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            return resp.json()
        except Exception as exc:
            logger.warning(f"Mail GET error: {exc}")
            return None

    def _new_api(self) -> bool:
        return "everlastingness" in self.api_url.lower()

    def _outlook(self) -> bool:
        return "outlook.tw" in self.api_url.lower()

    def _new_domain(self, domain: Optional[str]) -> str:
        raw = (domain or self.default_domain).strip()
        # The everlastingness endpoint currently accepts only the base domain;
        # a wildcard is treated as the base domain with a unique local part.
        return raw[2:] if raw.startswith("*.") else raw

    def _create_short(self) -> tuple[str, str]:
        """Create a short-domain mailbox (12h TTL, empty JSON body)."""
        url = f"{self.api_url}/api/v1/short/addresses"
        # Short-domain creation is open (no key) on both providers; a foreign
        # key (e.g. minecraft key against niceidc) would 401.
        headers = None
        last = "unknown"
        cat = (os.getenv("SHORT_CATEGORY") or "").strip()
        suf = (os.getenv("SHORT_SUFFIX") or "").strip()
        auto = cat.lower() == "auto"
        if auto:
            cat = ""
        if not auto and not cat and not suf and "mail.niceidc.cn" in self.api_url.lower():
            # niceidc 的自动队列会分到 Dynu 动态域名，Twitch 验证码投递不到；
            # dnshe 分类（us.ci/de5.net/ccwu.cc…）可以正常收码。
            cat = "dnshe"
        payload = {}
        if cat:
            payload["category"] = cat
        elif suf:
            payload["suffix"] = suf
        for attempt in range(1, _SHORT_RETRIES + 1):
            try:
                resp = self._session.post(url, json=payload, headers=headers,
                                          timeout=self.timeout)
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
                time.sleep(3)
                continue
            if resp.status_code == 200:
                data = resp.json() or {}
                email, token = data.get("email"), data.get("token")
                if email and token:
                    logger.debug(f"短期临时邮箱: {email} 到期={data.get('expires_at')}")
                    return str(email), str(token)
                last = f"response missing email/token: {data}"
                break
            server_wait = 0
            wait = 0.0
            if resp.status_code == 429:
                try:
                    server_wait = int(float(resp.headers.get("Retry-After") or 0))
                except (TypeError, ValueError):
                    server_wait = 0
                if server_wait <= 0:
                    try:
                        server_wait = int(
                            (resp.json() or {}).get("detail", {}).get("retry_after") or 0)
                    except (TypeError, ValueError, AttributeError):
                        server_wait = 0
                # Quota refills at the next natural minute; align to it (with a
                # small jitter so parallel workers don't stampede the boundary).
                wait = min(65.0, seconds_to_next_minute() + random.uniform(0.5, 1.5))
            elif resp.status_code == 503:
                wait = 5.0
            last = f"HTTP {resp.status_code}: {resp.text[:160]}"
            note = (f"服务器 retry_after={server_wait}s，对齐下一整分"
                    if resp.status_code == 429 else "稍后")
            logger.warning(f"短期邮箱建箱失败: {last}，{note} {wait:.1f}s 后重试 "
                           f"({attempt}/{_SHORT_RETRIES})")
            if resp.status_code not in (429, 503):
                break
            time.sleep(wait)
        raise RuntimeError(f"创建临时邮箱失败: {last}")

    def create_address(self, prefix: str = "tw", domain: Optional[str] = None) -> tuple[str, str]:
        username = f"{prefix}{secrets.token_hex(5)}"
        if self._short():
            return self._create_short()
        if self._outlook():
            if self._mailbox_factory is not None:
                if self._cached_address is not None:
                    return self._cached_address
                address, cookies = self._mailbox_factory()
                if not address:
                    raise RuntimeError("创建临时邮箱失败: outlook 浏览器建箱返回空")
                self._apply_cookies(cookies or {})
                logger.debug(f"临时邮箱: {address}")
                self._cached_address = (address, address)
                return self._cached_address
            global _OUTLOOK_BLOCK_UNTIL
            last_error = "unknown"
            for attempt in range(1, _OUTLOOK_RETRIES + 1):
                with _OUTLOOK_LOCK:
                    wait = _OUTLOOK_BLOCK_UNTIL - time.time()
                if wait > 0:
                    logger.info(f"outlook 建箱冷却中，等待 {wait:.0f}s ({attempt}/{_OUTLOOK_RETRIES})")
                    time.sleep(wait)
                try:
                    resp = self._session.post(
                        f"{self.api_url}/api/mailbox/random",
                        json={"human": ""},
                        headers={"X-Requested-With": "fetch",
                                 "Referer": f"{self.api_url}/"},
                        timeout=self.timeout,
                    )
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(f"outlook 建箱异常: {last_error}")
                    time.sleep(min(15, _OUTLOOK_WAIT))
                    continue
                if resp.status_code == 200:
                    mailbox = (resp.json() or {}).get("mailbox") or {}
                    address = mailbox.get("address")
                    if address:
                        logger.debug(f"临时邮箱: {address}")
                        return address, str(mailbox.get("id") or address)
                    last_error = "response without mailbox.address"
                elif resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After") or ""
                    try:
                        wait = max(_OUTLOOK_WAIT, int(float(retry_after)))
                    except (TypeError, ValueError):
                        wait = _OUTLOOK_WAIT
                    with _OUTLOOK_LOCK:
                        _OUTLOOK_BLOCK_UNTIL = max(_OUTLOOK_BLOCK_UNTIL, time.time() + wait)
                    last_error = "HTTP 429 rate limited"
                    logger.warning(f"outlook 建箱限流 429，{wait}s 后重试 ({attempt}/{_OUTLOOK_RETRIES})")
                else:
                    last_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
                    logger.warning(f"outlook 建箱失败: {last_error}")
                    break
            raise RuntimeError(f"创建临时邮箱失败: {last_error}")
        if self._new_api():
            use_domain = self._new_domain(domain)
            data = self._post(
                f"{self.api_url}/api/new_address",
                {"name": username, "domain": use_domain},
                headers={"X-API-Key": self.api_key} if self.api_key else None,
            )
            if not data or not data.get("address") or not data.get("jwt"):
                raise RuntimeError(f"创建临时邮箱失败: {data}")
            logger.debug(f"临时邮箱: {data['address']}")
            return data["address"], data["jwt"]

        use_domain = resolve_domain(domain or self.default_domain)
        if self.api_key:
            endpoint = f"{self.api_url}/api/v1/api/temp-addresses"
            headers = {"X-API-Key": self.api_key}
        else:
            endpoint = f"{self.api_url}/api/v1/addresses"
            headers = None
        data = self._post(endpoint, {"username": username, "domain": use_domain},
                          headers=headers)
        if not data or "email" not in data or "token" not in data:
            raise RuntimeError(f"创建临时邮箱失败: {data}")
        logger.debug(f"临时邮箱: {data['email']}")
        return data["email"], data["token"]

    def _emails(self, token: str) -> list[dict]:
        if self._short():
            data = self._get(f"{self.api_url}/api/v1/short/{token}/emails"
                             f"?page=1&per_page=50", timeout=10)
            return list((data or {}).get("emails", []))
        if self._outlook():
            data = self._get(f"{self.api_url}/api/messages?limit=50",
                             timeout=10,
                             headers={"X-Requested-With": "fetch",
                                      "Referer": f"{self.api_url}/"})
            return list((data or {}).get("messages", []))
        if self._new_api() or token.startswith("eyJ"):
            data = self._get(f"{self.api_url}/api/mails?limit=50&offset=0",
                             timeout=10,
                             headers={"Authorization": f"Bearer {token}"})
            return list((data or {}).get("results", []))
        data = self._get(f"{self.api_url}/api/v1/{token}/emails", timeout=10)
        return list((data or {}).get("emails", []))

    def wait_code(self, token: str, timeout: int = 120) -> Optional[str]:
        start = time.time()
        while time.time() - start < timeout:
            emails = self._emails(token)
            if self._outlook():
                logger.debug(f"outlook 收件箱: {len(emails)} 封")
                for m in emails[:3]:
                    logger.debug(f"outlook 邮件: {str(m.get('subject') or '')[:80]} "
                                 f"code={m.get('code')} preview={str(m.get('preview') or '')[:60]}")
            emails.sort(key=lambda m: str(m.get("received_at") or
                                         m.get("created_at") or ""), reverse=True)
            for mail in emails:
                subject = mail.get("subject", "")
                body = (mail.get("body") or mail.get("text") or
                        mail.get("content") or mail.get("html") or
                        mail.get("preview") or mail.get("code") or "")
                if self._short():
                    mail_id = str(mail.get("id") or "")
                    if mail_id and mail_id not in self._short_seen:
                        detail = self._get(
                            f"{self.api_url}/api/v1/short/{token}/emails/{mail_id}",
                            timeout=10)
                        if detail:
                            self._short_seen.add(mail_id)
                            subject = detail.get("subject") or subject
                            body = (detail.get("body_plain") or
                                    detail.get("body_html") or body)
                for text in (subject, body):
                    match = _CODE_RE.search(str(text or ""))
                    if match:
                        logger.debug(f"验证码: {match.group(1)} (subject={subject[:60]})")
                        return match.group(1)
            time.sleep(self.poll_interval)
        return None

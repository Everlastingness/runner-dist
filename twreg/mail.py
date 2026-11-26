"""Temporary mailbox client (everlastingness Temp Email API + legacy niceidc)."""

from __future__ import annotations

import re
import secrets
import time
from typing import Optional

import requests
from loguru import logger
from urllib3 import disable_warnings

disable_warnings()

_CODE_RE = re.compile(r"\b(\d{6})\b")


def resolve_domain(domain: str) -> str:
    """`*.olsbvgq.shop` -> random `<10 hex>.olsbvgq.shop`; anything else is used verbatim."""
    d = (domain or "").strip()
    if d.startswith("*."):
        return f"{secrets.token_hex(5)}.{d[2:]}"
    return d


class MailClient:
    def __init__(self, api_url: str, default_domain: str = "*.olsbvgq.shop",
                 api_key: str = "", poll_interval: float = 1.0, timeout: int = 15,
                 cookies: Optional[dict] = None):
        self.api_url = api_url.rstrip("/")
        self.default_domain = default_domain
        self.api_key = (api_key or "").strip()
        self.poll_interval = poll_interval
        self.timeout = timeout
        self._session = requests.Session()
        self._session.verify = False
        if cookies:
            from urllib.parse import urlparse
            host = urlparse(self.api_url).hostname or ""
            for name, value in cookies.items():
                self._session.cookies.set(name, value, domain=host, path="/")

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

    def create_address(self, prefix: str = "tw", domain: Optional[str] = None) -> tuple[str, str]:
        username = f"{prefix}{secrets.token_hex(5)}"
        if self._outlook():
            data = self._post(
                f"{self.api_url}/api/mailbox/random",
                {"human": ""},
                headers={"X-Requested-With": "fetch",
                         "Referer": f"{self.api_url}/"},
            )
            mailbox = (data or {}).get("mailbox") or {}
            address = mailbox.get("address")
            if not address:
                raise RuntimeError(f"创建临时邮箱失败: {data}")
            logger.debug(f"临时邮箱: {address}")
            return address, str(mailbox.get("id") or address)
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
                for text in (subject, body):
                    match = _CODE_RE.search(str(text or ""))
                    if match:
                        logger.debug(f"验证码: {match.group(1)} (subject={subject[:60]})")
                        return match.group(1)
            time.sleep(self.poll_interval)
        return None

"""Single-account registration through the Chromium (CloakBrowser) engine."""

from __future__ import annotations

import json
import time
from typing import Optional

from loguru import logger

from .config import CLIENT_ID
from .cookies import build_cookies, random_password
from .mail import MailClient
from .profile import random_password_length

EC_SUCCESS_VERIFY_SENT = 2026
EC_KASADA_REJECT = 5025
EC_DEVICE_LIMITED = 2014
EC_USERNAME_TAKEN = 5021
EC_EMAIL_DOMAIN_BLOCKED = 2002


def _body(response: dict) -> dict:
    body = response.get("body")
    if isinstance(body, dict):
        return body
    try:
        return json.loads(body or "")
    except Exception:
        return {}


def _birthday() -> dict:
    return {"day": 15, "month": 6, "year": 1995, "isOver18": True}


def register_one_chromium(session, mail: MailClient, index: int, *,
                          prefix: str = "tw", domain: str = "*.everlastingness.app",
                          password_len: int = 16, client_id: str = CLIENT_ID,
                          timeout: int = 180, code_wait: int = 45,
                          resend_max: int = 3,
                          password: Optional[str] = None) -> dict:
    if password is None:
        password = random_password(random_password_length())
    deadline = time.time() + timeout

    try:
        email, mail_token = mail.create_address(prefix, domain)
    except Exception as exc:
        return {"status": "failed", "error": f"create_email_failed: {exc}",
                "password": password}
    username = email.split("@")[0]
    base = {"username": username, "password": password, "email": email,
            "birthday": _birthday(), "email_verification_enabled": False,
            "client_id": client_id, "is_password_guide": "nist"}

    page = session.new_page()
    if not session.open_signup():
        return {"status": "kpsdk_not_ready", "error": "kpsdk_not_ready",
                "username": username, "email": email, "password": password}

    r1 = session.register(base)
    body1 = _body(r1)
    ec = body1.get("error_code")

    if ec == EC_KASADA_REJECT:
        logger.warning(f"[{index}] {username} step1 5025 Kasada 拒绝")
        return {"status": "kpsdk_reject", "error": "kasada_reject",
                "username": username, "email": email, "password": password}
    if ec == EC_DEVICE_LIMITED:
        logger.warning(f"[{index}] {username} step1 2014 设备限流")
        return {"status": "device_limited", "error": "device_limited",
                "username": username, "email": email, "password": password}
    if ec == EC_USERNAME_TAKEN:
        return {"status": "failed", "error": "username_taken",
                "username": username, "email": email, "password": password}
    if ec == EC_EMAIL_DOMAIN_BLOCKED:
        return {"status": "failed", "error": "email_domain_blocked",
                "username": username, "email": email, "password": password}
    if ec != EC_SUCCESS_VERIFY_SENT:
        logger.warning(f"[{index}] {username} step1 异常 HTTP={r1.get('status')} "
                       f"ec={ec} text={str(r1.get('text'))[:160]}")
        return {"status": "failed", "error": f"step1_ec={ec}",
                "username": username, "email": email, "password": password}
    logger.info(f"[{index}] {username} 验证码已发送")

    code = None
    resends = 0
    while time.time() < deadline:
        remaining = deadline - time.time()
        if remaining <= 5:
            break
        chunk = min(max(5, code_wait), int(remaining))
        code = mail.wait_code(mail_token, chunk)
        if code:
            break
        if resends >= resend_max:
            break
        resends += 1
        logger.warning(f"[{index}] {username} {chunk}s 未收到验证码 → "
                       f"重新发码 {resends}/{resend_max}")
        rr = session.register(base)
        bb = _body(rr)
        ec_r = bb.get("error_code")
        if ec_r == EC_KASADA_REJECT:
            return {"status": "kpsdk_reject", "error": "kasada_reject_resend",
                    "username": username, "email": email, "password": password}
        if ec_r == EC_DEVICE_LIMITED:
            return {"status": "device_limited", "error": "device_limited_resend",
                    "username": username, "email": email, "password": password}
        if ec_r == EC_EMAIL_DOMAIN_BLOCKED:
            return {"status": "failed", "error": "email_domain_blocked_resend",
                    "username": username, "email": email, "password": password}
        if ec_r != EC_SUCCESS_VERIFY_SENT:
            logger.warning(f"[{index}] {username} 重新发码异常 "
                           f"HTTP={rr.get('status')} ec={ec_r}")
            return {"status": "failed", "error": f"resend_ec={ec_r}",
                    "username": username, "email": email, "password": password}

    if not code:
        logger.warning(f"[{index}] {username} 验证码超时（重发 {resends} 次）")
        return {"status": "failed", "error": "verification_timeout",
                "username": username, "email": email, "password": password}
    logger.info(f"[{index}] {username} 收到验证码")

    step2 = dict(base)
    step2["email_verification_code"] = code
    r2 = {}
    status2 = 0
    body2 = {}
    for attempt in range(1, 4):
        r2 = session.register(step2)
        status2 = r2.get("status")
        body2 = _body(r2)
        if status2 == 200:
            break
        ec2 = body2.get("error_code")
        if ec2 == EC_KASADA_REJECT:
            logger.warning(f"[{index}] {username} step2 5025 Kasada 拒绝")
            return {"status": "kpsdk_reject", "error": "kasada_reject_step2",
                    "username": username, "email": email, "password": password}
        if ec2 == EC_DEVICE_LIMITED:
            logger.warning(f"[{index}] {username} step2 2014 设备限流")
            return {"status": "device_limited", "error": "device_limited_step2",
                    "username": username, "email": email, "password": password}
        logger.warning(f"[{index}] {username} step2 HTTP={status2} ec={ec2} "
                       f"(try {attempt}/3) {str(r2.get('text'))[:160]}")
        if attempt < 3:
            time.sleep(random_uniform(2.0, 4.0))

    if status2 != 200:
        return {"status": "failed", "error": f"step2_http_{status2}",
                "username": username, "email": email, "password": password}

    access_token = body2.get("access_token")
    user_id = body2.get("userID") or body2.get("user_id") or body2.get("userid")
    if not access_token or not user_id:
        return {"status": "failed", "error": "step2_no_token",
                "username": username, "email": email, "password": password}

    cookies = build_cookies(access_token, user_id, username)
    logger.info(f"[{index}] {username} 注册成功 (uid={user_id} "
                f"token={access_token[:4]}***)")
    return {"status": "success", "username": username, "email": email,
            "password": password, "access_token": access_token,
            "user_id": str(user_id), "cookies": cookies}


def random_uniform(a: float, b: float) -> float:
    import random
    return random.uniform(a, b)

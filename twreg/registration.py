"""Single-account registration: Step1 -> mailbox poll -> Step2 -> cookie set."""

from __future__ import annotations

import json
import time
from typing import Optional

from loguru import logger

from .config import CLIENT_ID
from .cookies import build_cookies, random_password
from .mail import MailClient
from .profile import (random_birthday, random_email_prefix,
                      random_password_length, random_username)

EC_SUCCESS_VERIFY_SENT = 2026
EC_KASADA_REJECT = 5025
EC_DEVICE_LIMITED = 2014
EC_USERNAME_TAKEN = 5021
EC_EMAIL_DOMAIN_BLOCKED = 2002


def birthday() -> dict:
    return {"day": 15, "month": 6, "year": 1995, "isOver18": True}


def _body(resp: dict) -> dict:
    try:
        return json.loads(resp.get("body") or "")
    except Exception:
        return {}


def register_one(session, mail: MailClient, index: int, *,
                 prefix: str = "tw", domain: str = "*.everlastingness.app",
                 password_len: int = 16, client_id: str = CLIENT_ID,
                 profile_random: bool = True, timeout: int = 180,
                 code_wait: int = 45, resend_max: int = 3,
                 password: Optional[str] = None) -> dict:
    if password is None:
        password = random_password(random_password_length() if profile_random
                                   else password_len)
    deadline = time.time() + timeout

    mail_prefix = random_email_prefix() if profile_random else prefix
    try:
        email, mail_token = mail.create_address(mail_prefix, domain)
    except Exception as exc:
        return {"status": "failed", "error": f"create_email_failed: {exc}", "password": password}
    username = random_username() if profile_random else email.split("@")[0]
    birth = random_birthday() if profile_random else birthday()

    base = {"username": username, "password": password, "email": email,
            "birthday": birth, "email_verification_enabled": False,
            "client_id": client_id, "is_password_guide": "nist"}

    # Step 1: request the verification code
    r1 = session.register(base)
    b1 = _body(r1)
    ec = b1.get("error_code")
    if ec == EC_KASADA_REJECT:
        logger.warning(f"[{index}] {username} step1 5025 Kasada 拒绝")
        return {"status": "kpsdk_reject", "error": "kasada_reject", "username": username,
                "email": email, "password": password}
    if ec == EC_DEVICE_LIMITED:
        logger.warning(f"[{index}] {username} step1 2014 设备限流")
        return {"status": "device_limited", "error": "device_limited", "username": username,
                "email": email, "password": password}
    if ec == EC_USERNAME_TAKEN:
        return {"status": "failed", "error": "username_taken", "username": username,
                "email": email, "password": password}
    if ec == EC_EMAIL_DOMAIN_BLOCKED:
        logger.warning(f"[{index}] {username} step1 2002 邮箱域名被 Twitch 拉黑")
        return {"status": "failed", "error": "email_domain_blocked", "username": username,
                "email": email, "password": password}
    if ec != EC_SUCCESS_VERIFY_SENT:
        logger.warning(f"[{index}] {username} step1 异常 HTTP={r1.get('status')} ec={ec} "
                       f"body={str(r1.get('body'))[:120]}")
        return {"status": "failed", "error": f"step1_ec={ec}", "username": username,
                "email": email, "password": password}
    sent_at = time.time()
    logger.info(f"[{index}] {username} 验证码已发送")

    # Step 2: poll the mailbox, 45s per attempt, resend up to 3 times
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
        ec_r = _body(rr).get("error_code")
        if ec_r == EC_KASADA_REJECT:
            return {"status": "kpsdk_reject", "error": "kasada_reject_resend",
                    "username": username, "email": email, "password": password}
        if ec_r == EC_DEVICE_LIMITED:
            return {"status": "device_limited", "error": "device_limited_resend",
                    "username": username, "email": email, "password": password}
        if ec_r != EC_SUCCESS_VERIFY_SENT:
            logger.warning(f"[{index}] {username} 重新发码异常 ec={ec_r}")
            return {"status": "failed", "error": f"resend_ec={ec_r}",
                    "username": username, "email": email, "password": password}
    if not code:
        logger.warning(f"[{index}] {username} 验证码超时（重发 {resends} 次）")
        return {"status": "failed", "error": "verification_timeout", "username": username,
                "email": email, "password": password}
    logger.info(f"[{index}] {username} 收到验证码（等信 {time.time() - sent_at:.1f}s）")

    # Step 3: submit the code
    step2 = dict(base)
    step2["email_verification_code"] = code
    r2 = session.register(step2)
    b2 = _body(r2)
    if r2.get("status") != 200:
        ec2 = b2.get("error_code")
        if ec2 == EC_DEVICE_LIMITED:
            logger.warning(f"[{index}] {username} step2 2014 设备限流（会话用尽）")
            return {"status": "device_limited", "error": "device_limited", "username": username,
                    "email": email, "password": password}
        if ec2 == 2008:
            logger.warning(f"[{index}] {username} step2 2008 用户名/资料不可用（撞名或被拦），换名重试")
            return {"status": "failed", "error": "username_unavailable", "username": username,
                    "email": email, "password": password}
        logger.warning(f"[{index}] {username} step2 失败 HTTP={r2.get('status')} ec={ec2}")
        return {"status": "failed", "error": f"step2_http_{r2.get('status')}_ec{ec2}",
                "username": username, "email": email, "password": password}

    access_token = b2.get("access_token")
    user_id = b2.get("userID") or b2.get("user_id") or b2.get("userid")
    if not access_token or not user_id:
        return {"status": "failed", "error": "step2_no_token", "username": username,
                "email": email, "password": password}

    cookies = build_cookies(access_token, user_id, username)
    logger.info(f"[{index}] {username} 注册成功 (uid={user_id} token={access_token[:4]}***)")
    return {"status": "success", "username": username, "email": email, "password": password,
            "access_token": access_token, "user_id": str(user_id), "cookies": cookies}

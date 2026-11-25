#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""URnetwork (ur.io) 即时账号注册客户端 —— 纯 HTTP 协议实现，无需浏览器。

协议逆向结果（2026-11-18 抓包 https://ur.io 的 Create Instant Account 流程）：

    POST https://api.bringyour.com/auth/network-create
    Content-Type: application/json
    X-Client-Version: 1.0.0-ur

    {
      "time_zone": "Asia/Shanghai",
      "locales": ["zh-CN", "zh"],
      "guest_mode": true,
      "network_name": "guest-<uuid4>",   # 客户端生成，服务端会替换成 "word-word-NN"
      "terms": true,                     # 必须 true，否则服务端拒绝
      "product_updates": true
    }

    200 -> {
      "network": {"by_jwt": "<ES256 JWT, exp=+30d>",
                  "network_id": "<uuid>", "network_name": "song-protect-35"},
      "seedphrase": "<24 个英文单词>"    # 仅此一次返回，丢了就丢号
    }

整个注册只有一个请求，无验证码、无邮箱、无设备指纹校验。guest_mode=true
时服务端直接签发 bearer token 并返回助记词。

用法:
    python ur_instant.py create                     # 注册 1 个
    python ur_instant.py create -n 5 --delay 3      # 连续注册 5 个，间隔 3s
    python ur_instant.py create --referral ABC123   # 带推荐码
    python ur_instant.py create --verify            # 注册后校验 JWT 可用性
    python ur_instant.py list                       # 列出已注册账号
    python ur_instant.py export --out accounts.csv  # 导出 CSV
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import requests

API_BASE = "https://api.bringyour.com"
CREATE_PATH = "/auth/network-create"
CLIENT_VERSION = "1.0.0-ur"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
]

LOCALES = [
    ("Asia/Shanghai", ["zh-CN", "zh"]),
    ("Asia/Tokyo", ["ja-JP", "ja"]),
    ("Europe/Berlin", ["de-DE", "de"]),
    ("America/New_York", ["en-US", "en"]),
    ("Europe/London", ["en-GB", "en"]),
]


class RegisterError(RuntimeError):
    """服务端返回非 200 或响应体不符合协议。"""


def random_identity() -> tuple[str, dict[str, Any]]:
    """生成一组随机的客户端身份参数（UA + 时区/语言）。"""
    tz, locales = random.choice(LOCALES)
    return random.choice(USER_AGENTS), {"time_zone": tz, "locales": locales}


def build_request_body(referral: str | None, product_updates: bool) -> dict[str, Any]:
    ua, identity = random_identity()
    body: dict[str, Any] = {
        **identity,
        "guest_mode": True,
        "network_name": f"guest-{uuid.uuid4()}",
        "terms": True,
        "product_updates": product_updates,
    }
    if referral:
        body["referral_code"] = referral
    return body


def request_headers(ua: str) -> dict[str, str]:
    return {
        "User-Agent": ua,
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Origin": "https://ur.io",
        "Referer": "https://ur.io/",
        "X-Client-Version": CLIENT_VERSION,
        "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """只解 payload，不验签。用于取 user_id / exp。"""
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:
        return {}


def create_account(
    session: requests.Session,
    referral: str | None = None,
    product_updates: bool = True,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """调用 /auth/network-create 注册一个即时账号，成功返回结构化记录。"""
    ua = random.choice(USER_AGENTS)
    body = build_request_body(referral, product_updates)
    started = time.time()
    resp = session.post(
        f"{API_BASE}{CREATE_PATH}",
        data=json.dumps(body),
        headers=request_headers(ua),
        timeout=timeout,
    )
    elapsed_ms = int((time.time() - started) * 1000)

    if resp.status_code != 200:
        raise RegisterError(f"HTTP {resp.status_code}: {resp.text[:300]}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise RegisterError(f"响应不是 JSON: {resp.text[:200]}") from exc

    network = payload.get("network") or {}
    jwt = network.get("by_jwt")
    seedphrase = payload.get("seedphrase")
    if not jwt or not seedphrase:
        raise RegisterError(f"响应缺少 by_jwt / seedphrase: {json.dumps(payload)[:300]}")

    claims = decode_jwt_payload(jwt)
    return {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "network_id": network.get("network_id") or claims.get("network_id"),
        "network_name": network.get("network_name"),
        "user_id": claims.get("user_id") or claims.get("sub"),
        "jwt": jwt,
        "jwt_exp": claims.get("exp"),
        "seedphrase": seedphrase,
        "seed_words": len(seedphrase.split()),
        "referral_code": referral,
        "latency_ms": elapsed_ms,
        "user_agent": ua,
        "time_zone": body["time_zone"],
        "locales": body["locales"],
    }


def verify_jwt(record: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    """用 Bearer 探测需要鉴权的端点，确认 JWT 在服务端被接受。

    实测（2026-11-18）：带 Origin/Referer/User-Agent 时 /network/user 与
    /auth/network-refresh 均 200；缺这些 header 时网关直接 401
    "Not authorized."，token 本身没问题。
    """
    probes = [
        ("GET", "/auth/refresh", None),
        ("GET", "/network/user", None),
        ("POST", "/auth/network-refresh", None),
    ]
    headers = {
        "Authorization": f"Bearer {record['jwt']}",
        "X-Client-Version": CLIENT_VERSION,
        "Accept": "*/*",
        "User-Agent": record.get("user_agent", USER_AGENTS[0]),
        "Origin": "https://ur.io",
        "Referer": "https://ur.io/",
    }
    results = {}
    for method, path, payload in probes:
        try:
            r = requests.request(
                method,
                f"{API_BASE}{path}",
                headers={**headers, **({"Content-Type": "application/json"} if payload else {})},
                data=json.dumps(payload) if payload else None,
                timeout=timeout,
            )
            results[path] = {"status": r.status_code, "body": r.text[:120]}
        except requests.RequestException as exc:
            results[path] = {"status": None, "error": str(exc)[:120]}
    return results


def refresh_jwt(record: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    """POST /auth/network-refresh，用旧 by_jwt 换新 by_jwt（延长 30 天）。"""
    headers = {
        "Authorization": f"Bearer {record['jwt']}",
        "X-Client-Version": CLIENT_VERSION,
        "Accept": "*/*",
        "User-Agent": record.get("user_agent", USER_AGENTS[0]),
        "Origin": "https://ur.io",
        "Referer": "https://ur.io/",
    }
    resp = requests.post(f"{API_BASE}/auth/network-refresh", headers=headers, timeout=timeout)
    if resp.status_code != 200:
        raise RegisterError(f"刷新失败 HTTP {resp.status_code}: {resp.text[:200]}")
    new_jwt = (resp.json() or {}).get("by_jwt")
    if not new_jwt:
        raise RegisterError(f"刷新响应缺少 by_jwt: {resp.text[:200]}")
    claims = decode_jwt_payload(new_jwt)
    updated = dict(record)
    updated.update(
        jwt=new_jwt,
        jwt_exp=claims.get("exp"),
        refreshed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    return updated


def load_records(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def append_record(path: str, record: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def cmd_create(args: argparse.Namespace) -> int:
    session = requests.Session()
    success, failures = 0, []
    for index in range(1, args.count + 1):
        try:
            record = create_account(
                session,
                referral=args.referral,
                product_updates=not args.no_updates,
            )
            append_record(args.out, record)
            success += 1
            print(
                f"[{index}/{args.count}] OK  {record['network_name']:<22} "
                f"id={record['network_id']}  {record['latency_ms']}ms",
                flush=True,
            )
            print(f"       seed: {' '.join(record['seedphrase'].split()[:4])} ... "
                  f"({record['seed_words']} words)", flush=True)
            if args.verify:
                print(f"       verify: {json.dumps(verify_jwt(record), ensure_ascii=False)}",
                      flush=True)
        except (RegisterError, requests.RequestException) as exc:
            failures.append(str(exc))
            print(f"[{index}/{args.count}] FAIL {exc}", flush=True)
        except Exception as exc:  # 兜底，避免整批中断
            failures.append(f"{type(exc).__name__}: {exc}")
            print(f"[{index}/{args.count}] FAIL {type(exc).__name__}: {exc}", flush=True)
        if index < args.count:
            time.sleep(args.delay + random.uniform(0, 1.5))

    print(f"\n完成: 成功 {success} / {args.count}，写入 {args.out}")
    if failures:
        print(f"失败 {len(failures)} 条，最后一条: {failures[-1]}")
    return 0 if success == args.count else 1


def cmd_refresh(args: argparse.Namespace) -> int:
    records = load_records(args.out)
    if not records:
        print(f"{args.out} 里没有可刷新的账号。")
        return 0
    refreshed, failed = [], 0
    for index, rec in enumerate(records, 1):
        try:
            refreshed.append(refresh_jwt(rec))
            print(f"[{index}/{len(records)}] OK  {rec['network_name']}  jwt 已续期", flush=True)
        except (RegisterError, requests.RequestException) as exc:
            refreshed.append(rec)
            failed += 1
            print(f"[{index}/{len(records)}] FAIL {rec['network_name']}: {exc}", flush=True)
        if index < len(records):
            time.sleep(args.delay)
    with open(args.out, "w", encoding="utf-8") as fh:
        for rec in refreshed:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"\n续期完成: 成功 {len(records) - failed} / {len(records)} -> {args.out}")
    return 0 if failed == 0 else 1


def cmd_list(args: argparse.Namespace) -> int:
    records = load_records(args.out)
    if not records:
        print(f"{args.out} 里还没有账号。")
        return 0
    print(f"共 {len(records)} 个账号\n")
    print(f"{'created_at':<26}{'network_name':<24}{'network_id':<38}seed(word1-3)")
    for rec in records:
        words = " ".join(rec["seedphrase"].split()[:3])
        print(f"{rec['created_at']:<26}{rec['network_name']:<24}{rec['network_id']:<38}{words}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    records = load_records(args.out)
    fields = ["created_at", "network_name", "network_id", "user_id",
              "seedphrase", "jwt", "referral_code"]
    with open(args.csv, "w", encoding="utf-8-sig", newline="") as fh:
        writer = __import__("csv").DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    print(f"已导出 {len(records)} 行 -> {args.csv}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="URnetwork 即时账号注册器")
    parser.add_argument("command", choices=["create", "refresh", "list", "export"])
    parser.add_argument("-n", "--count", type=int, default=1, help="注册数量（默认 1）")
    parser.add_argument("--delay", type=float, default=3.0, help="批量注册间隔秒数（默认 3）")
    parser.add_argument("--referral", default=None, help="推荐码，可选")
    parser.add_argument("--no-updates", action="store_true", help="关闭产品邮件订阅 flag")
    parser.add_argument("--verify", action="store_true", help="注册后探测 JWT 鉴权端点")
    parser.add_argument("--out", default="accounts.jsonl", help="账号记录文件（jsonl）")
    parser.add_argument("--csv", default="accounts.csv", help="export 输出路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.count < 1:
        print("--count 至少为 1", file=sys.stderr)
        return 2
    handlers = {"create": cmd_create, "refresh": cmd_refresh, "list": cmd_list,
                "export": cmd_export}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
